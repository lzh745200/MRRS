# -*- coding: utf-8 -*-
"""P1 三层备份保留（7 日 / 4 周 / 12 月）与 3-2-1 规范校验测试。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
import sqlalchemy as sa
from fastapi import HTTPException
from sqlalchemy.orm import sessionmaker

from app.api.v1.system import backup as backup_api
from app.models.system_config import SystemConfig
from app.services import backup_scheduler as bs
from app.services import backup_service as bsvc
from app.services.backup_service import BackupService


@pytest.fixture()
def session(tmp_path):
    engine = sa.create_engine(f"sqlite:///{(tmp_path / 'bk.db').as_posix()}")
    SystemConfig.__table__.create(engine)
    db = sessionmaker(bind=engine)()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


class TestRetentionPlan:
    def test_settings_defaults_custom_and_invalid(self, monkeypatch):
        assert bsvc.get_backup_retention_settings(lambda k, d=None: d) == {
            "tiered_enabled": True,
            "daily_days": 7,
            "weekly_weeks": 4,
            "monthly_months": 12,
            "legacy_days": 7,
        }
        custom = lambda k, d=None: {  # noqa: E731
            "backup_tiered_retention": "false",
            "backup_tier_daily_days": "10",
            "backup_tier_weekly_weeks": "abc",
            "backup_tier_monthly_months": "0",
            "backup_retention_days": "5",
        }.get(k, d)
        cfg = bsvc.get_backup_retention_settings(custom)
        assert cfg["tiered_enabled"] is False
        assert cfg["daily_days"] == 10
        assert cfg["weekly_weeks"] == 4
        assert cfg["monthly_months"] == 12
        assert cfg["legacy_days"] == 5
        # getter 为空（None）时走系统配置默认值
        monkeypatch.setattr(
            "app.services.system_config_service.get_config",
            lambda key, default=None: default,
        )
        assert bsvc.get_backup_retention_settings()["tiered_enabled"] is True

    def test_coerce_utc_and_buckets(self):
        assert bsvc._coerce_utc(None) is None
        assert bsvc._coerce_utc("bad") is None
        assert bsvc._coerce_utc(123) is None
        naive = datetime(2026, 1, 1, 8, 0)
        assert bsvc._coerce_utc(naive) == datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
        aware = bsvc._coerce_utc("2026-01-01T16:00:00+08:00")
        assert aware == datetime(2026, 1, 1, 8, 0, tzinfo=timezone.utc)
        assert bsvc._month_buckets(datetime(2026, 1, 15, tzinfo=timezone.utc), 3) == {
            (2026, 1), (2025, 12), (2025, 11)
        }
        assert bsvc._month_buckets(datetime(2026, 1, 15, tzinfo=timezone.utc), 0) == set()
        assert bsvc._week_buckets(NOW, 0) == set()
        assert len(bsvc._week_buckets(NOW, 4)) == 4

    def test_plan_tiered_daily_weekly_monthly_unknown(self):
        entries = [
            ("d1", NOW - timedelta(days=1)),
            ("d2", NOW - timedelta(days=3)),
            ("future", NOW + timedelta(days=2)),
            ("w52_new", datetime(2026, 12, 23, 10, tzinfo=timezone.utc)),
            ("w52_old", datetime(2026, 12, 21, 10, tzinfo=timezone.utc)),
            ("w51_new", datetime(2026, 12, 17, 10, tzinfo=timezone.utc)),
            ("w51_old", datetime(2026, 12, 15, 10, tzinfo=timezone.utc)),
            ("nov2", datetime(2026, 11, 20, 10, tzinfo=timezone.utc)),
            ("nov1", datetime(2026, 11, 10, 10, tzinfo=timezone.utc)),
            ("old", datetime(2025, 12, 15, 10, tzinfo=timezone.utc)),
            ("bad", "not-a-date"),
        ]
        plan = bsvc.plan_tiered_retention(entries, now=NOW)
        assert set(plan["delete"]) == {"w52_old", "w51_old", "nov1", "old"}
        keep = plan["keep"]
        assert keep["d1"] == {"daily", "monthly"}
        assert keep["d2"] == {"daily"}
        assert keep["future"] == {"daily", "weekly"}
        assert keep["w52_new"] == {"weekly"}
        assert keep["w51_new"] == {"weekly"}
        assert keep["nov2"] == {"monthly"}
        assert keep["bad"] == {"unknown"}
        assert plan["tier_counts"] == {"daily": 3, "weekly": 3, "monthly": 2, "unknown": 1}
        # 自定义窗口：仅按日层保留，其余删除
        short = bsvc.plan_tiered_retention(
            entries, now=NOW, daily_days=1, weekly_weeks=0, monthly_months=0
        )
        assert "d2" in short["delete"] and "w52_new" in short["delete"]


class TestTieredCleanup:
    def _seed(self, session, tmp_path, name, created_at, *, create_file=True):
        path = tmp_path / name
        if create_file:
            path.write_bytes(b"zip")
        row = SystemConfig(
            key=f"backup_{created_at.strftime('%Y%m%d')}_{name.replace('.zip', '')}",
            value=str(path),
            created_at=created_at,
            description="备份",
        )
        session.add(row)
        session.commit()
        return row, path

    def test_cleanup_deletes_old_keeps_tiers_and_tolerates_failures(self, session, tmp_path, monkeypatch):
        svc = BackupService(session, backup_dir=str(tmp_path))
        old_row, old_path = self._seed(session, tmp_path, "old.zip", datetime(2025, 12, 15, tzinfo=timezone.utc))
        keep_row, keep_path = self._seed(session, tmp_path, "keep.zip", datetime(2026, 12, 30, tzinfo=timezone.utc))
        miss_row, miss_path = self._seed(
            session, tmp_path, "missing.zip", datetime(2025, 12, 1, tzinfo=timezone.utc), create_file=False
        )
        fail_row, fail_path = self._seed(
            session, tmp_path, "fail.zip", datetime(2025, 12, 2, tzinfo=timezone.utc)
        )
        orig_unlink = bsvc.os.unlink

        def fake_unlink(path):
            if str(path) == str(fail_path):
                raise PermissionError("locked")
            return orig_unlink(path)

        monkeypatch.setattr(bsvc.os, "unlink", fake_unlink)
        result = svc.cleanup_by_tiered_retention(now=NOW)
        assert result["deleted"] == 2  # old + missing 记录
        assert result["kept"] == 2 and result["total"] == 4
        assert not old_path.exists() and keep_path.exists()
        assert session.query(SystemConfig).filter_by(id=old_row.id).first() is None
        assert session.query(SystemConfig).filter_by(id=miss_row.id).first() is None
        assert session.query(SystemConfig).filter_by(id=fail_row.id).first() is not None
        assert fail_path.exists() and keep_row is not None
        # 再次清理（仅剩失败记录仍被保留）：deleted=0，不 commit
        again = svc.cleanup_by_tiered_retention(now=NOW)
        assert again["deleted"] == 0
        # 默认 now 走当前时间
        assert svc.cleanup_by_tiered_retention()["total"] >= 2

    def test_volume_key_and_location_inspection(self, tmp_path, monkeypatch):
        monkeypatch.setattr(bsvc.os.path, "splitdrive", lambda p: ("C:", "\\x"))
        assert bsvc._volume_key("x") == "c:"
        monkeypatch.setattr(bsvc.os.path, "splitdrive", lambda p: ("", p))
        assert bsvc._volume_key(str(tmp_path)).startswith("dev:")
        monkeypatch.setattr(bsvc.os, "stat", MagicMock(side_effect=OSError("gone")))
        assert bsvc._volume_key("never") == "root"
        monkeypatch.undo()

        empty = bsvc._inspect_backup_location("external", "")
        assert empty["configured"] is False and empty["has_backup"] is False
        missing = bsvc._inspect_backup_location("external", str(tmp_path / "nope"))
        assert missing["exists"] is False
        (tmp_path / "a.zip").write_bytes(b"x")
        (tmp_path / "b.zip").write_bytes(b"x")
        (tmp_path / "sub.zip").mkdir()
        found = bsvc._inspect_backup_location("offsite", str(tmp_path))
        assert found["exists"] is True and found["backup_count"] == 2
        assert found["latest_backup"] == "b.zip" and found["has_backup"] is True
        assert found["volume"] is not None
        # 列目录失败（权限/介质错误）按 0 个备份处理
        monkeypatch.setattr(bsvc.Path, "iterdir", MagicMock(side_effect=OSError("denied")))
        broken = bsvc._inspect_backup_location("offsite", str(tmp_path))
        assert broken["backup_count"] == 0 and broken["has_backup"] is False
        monkeypatch.undo()

    def test_build_321_report_compliant_and_gaps(self, tmp_path, monkeypatch):
        primary, external, offsite = tmp_path / "p", tmp_path / "e", tmp_path / "o"
        for folder in (primary, external, offsite):
            folder.mkdir()
        # 空目录：全部不达标
        empty = bsvc.build_backup_321_report(str(primary), "", str(offsite))
        assert empty["compliant"] is False and len(empty["gaps"]) == 3
        assert empty["offsite"] == {"configured": True, "has_backup": False}

        for folder in (primary, external, offsite):
            (folder / "b.zip").write_bytes(b"x")
        volumes = {str(primary): "d:", str(external): "e:", str(offsite): "e:"}
        monkeypatch.setattr(bsvc, "_volume_key", lambda p: volumes[p])
        ok = bsvc.build_backup_321_report(str(primary), str(external), str(offsite))
        assert ok["compliant"] is True and ok["gaps"] == []
        assert ok["copies"]["count"] == 3 and ok["media"]["count"] == 2
        assert ok["offsite"]["has_backup"] is True

        # 两份副本同介质 + 无异地 → 三条差距
        monkeypatch.setattr(bsvc, "_volume_key", lambda p: "d:")
        bad = bsvc.build_backup_321_report(str(primary), str(external), str(tmp_path / "none"))
        assert bad["compliant"] is False
        assert bad["media"]["count"] == 1

    def test_cleanup_retry_decorator_wrapped(self, tmp_path, monkeypatch):
        # 验证 cleanup_by_tiered_retention 与旧清理一样带死锁重试包装
        assert hasattr(BackupService.cleanup_by_tiered_retention, "__wrapped__")


class TestRetentionApi:
    def _user(self, role="admin"):
        return SimpleNamespace(id=1, username="admin", role=role, is_superuser=True)

    async def test_get_retention_and_321(self, session, tmp_path, monkeypatch):
        bdir = tmp_path / "backups"
        bdir.mkdir()
        row = SystemConfig(
            key="backup_20261230_010101_1_abc",
            value=str(bdir / "old.zip"),
            created_at=datetime(2025, 12, 1, tzinfo=timezone.utc),
            description="旧备份",
        )
        session.add(row)
        session.commit()
        (bdir / "old.zip").write_bytes(b"x")
        cfg = {
            "backup_target_dir": str(bdir),
            "backup_external_dir": str(tmp_path / "ext"),
            "backup_offsite_dir": str(tmp_path / "off"),
            "backup_tier_daily_days": "7",
            "backup_tier_weekly_weeks": "4",
            "backup_tier_monthly_months": "12",
        }
        monkeypatch.setattr(backup_api, "get_config", lambda k, d=None: cfg.get(k, d))
        resp = await backup_api.get_backup_retention(db=session, current_user=self._user())
        data = resp["data"]
        assert data["settings"]["tiered_enabled"] is True
        assert data["dirs"]["primary"] == str(bdir)
        assert data["total_backups"] == 1
        assert data["planned_delete"] == ["old.zip"]
        assert data["tier_counts"]["monthly"] == 0

        (tmp_path / "ext").mkdir()
        (tmp_path / "ext" / "e.zip").write_bytes(b"x")
        monkeypatch.setattr(bsvc, "_volume_key", lambda p: "ext" if "ext" in p else "prim")
        comp = await backup_api.check_backup_321_compliance(db=session, current_user=self._user())
        assert comp["data"]["copies"]["count"] == 2
        assert comp["data"]["compliant"] is False

    async def test_update_retention(self, session, tmp_path, monkeypatch):
        cfg: dict = {}
        sets: dict = {}
        monkeypatch.setattr(backup_api, "get_config", lambda k, d=None: cfg.get(k, d))

        def fake_set(key, value, desc=""):
            sets[key] = value
            cfg[key] = value

        monkeypatch.setattr(backup_api, "set_config", fake_set)
        audit = MagicMock()
        monkeypatch.setattr(backup_api, "log_audit", audit)
        monkeypatch.setattr(backup_api, "get_backup_path", lambda: tmp_path / "default")
        body = backup_api.BackupRetentionUpdate(
            tiered_retention=False,
            daily_days=10,
            weekly_weeks=6,
            monthly_months=24,
            legacy_retention_days=14,
            external_dir=str(tmp_path / "ext"),
            offsite_dir=str(tmp_path / "off"),
        )
        resp = await backup_api.update_backup_retention(
            body=body, db=session, current_user=self._user()
        )
        assert resp["data"]["settings"]["tiered_enabled"] is False
        assert sets["backup_tiered_retention"] == "false"
        assert sets["backup_tier_daily_days"] == "10"
        assert sets["backup_tier_weekly_weeks"] == "6"
        assert sets["backup_tier_monthly_months"] == "24"
        assert sets["backup_retention_days"] == "14"
        assert sets["backup_external_dir"] == str(tmp_path / "ext")
        assert sets["backup_offsite_dir"] == str(tmp_path / "off")
        assert set(audit.call_args.kwargs["details"]["changed"]) >= {
            "tiered_retention", "daily_days", "external_dir"
        }
        # 清空目录
        cleared = await backup_api.update_backup_retention(
            body=backup_api.BackupRetentionUpdate(external_dir="  ", offsite_dir=""),
            db=session, current_user=self._user(),
        )
        assert sets["backup_external_dir"] == "" and sets["backup_offsite_dir"] == ""
        assert cleared["data"]["dirs"]["external"] == ""
        # 相对路径 → 400
        with pytest.raises(HTTPException) as e1:
            await backup_api.update_backup_retention(
                body=backup_api.BackupRetentionUpdate(external_dir="relative/dir"),
                db=session, current_user=self._user(),
            )
        assert e1.value.status_code == 400
        # 静态下载目录 → 400
        monkeypatch.setattr(backup_api, "_is_public_web_dir", lambda p: True)
        with pytest.raises(HTTPException) as e2:
            await backup_api.update_backup_retention(
                body=backup_api.BackupRetentionUpdate(offsite_dir=str(tmp_path / "pub")),
                db=session, current_user=self._user(),
            )
        assert e2.value.status_code == 400
        # 非管理员 → 403
        normal = SimpleNamespace(id=2, username="u", role="user", is_superuser=False)
        with pytest.raises(HTTPException) as e3:
            await backup_api.update_backup_retention(
                body=backup_api.BackupRetentionUpdate(daily_days=7),
                db=session, current_user=normal,
            )
        assert e3.value.status_code in (403, 401)


class TestSchedulerTieredCleanup:
    def test_tiered_branch_calls_cleanup_and_returns_daily(self):
        cfg = {
            "backup_tiered_retention": "true",
            "backup_tier_daily_days": "8",
            "backup_tier_weekly_weeks": "5",
            "backup_tier_monthly_months": "18",
            "backup_retention_days": "7",
        }
        svc = MagicMock()
        svc.cleanup_by_tiered_retention.return_value = {"deleted": 2}
        with patch.object(bs, "get_config", lambda k, d=None: cfg.get(k, d)), \
             patch.object(bs, "BackupService", return_value=svc):
            assert bs._cleanup_expired_backups(MagicMock()) == 8
        svc.cleanup_by_tiered_retention.assert_called_once_with(
            daily_days=8, weekly_weeks=5, monthly_months=18
        )

    def test_tiered_zero_deleted_and_exception_fallback(self):
        cfg = {"backup_tiered_retention": "true", "backup_tier_daily_days": "7"}
        svc = MagicMock()
        svc.cleanup_by_tiered_retention.return_value = {"deleted": 0}
        with patch.object(bs, "get_config", lambda k, d=None: cfg.get(k, d)), \
             patch.object(bs, "BackupService", return_value=svc):
            assert bs._cleanup_expired_backups(MagicMock()) == 7
        svc.cleanup_by_tiered_retention.side_effect = RuntimeError("disk")
        with patch.object(bs, "get_config", lambda k, d=None: cfg.get(k, d)), \
             patch.object(bs, "BackupService", return_value=svc):
            assert bs._cleanup_expired_backups(MagicMock()) == 7

    def test_legacy_branch_when_tiered_false(self):
        cfg = {
            "backup_tiered_retention": "false",
            "backup_tier_daily_days": "7",
            "backup_retention_days": "9",
        }
        svc = MagicMock()
        svc.cleanup_by_retention_days.return_value = 1
        with patch.object(bs, "get_config", lambda k, d=None: cfg.get(k, d)), \
             patch.object(bs, "BackupService", return_value=svc):
            assert bs._cleanup_expired_backups(MagicMock()) == 9
        svc.cleanup_by_retention_days.assert_called_once_with(9)

    def test_legacy_zero_deleted_returns_legacy_days(self):
        cfg = {"backup_tiered_retention": "false", "backup_retention_days": "5"}
        svc = MagicMock()
        svc.cleanup_by_retention_days.return_value = 0
        with patch.object(bs, "get_config", lambda k, d=None: cfg.get(k, d)), \
             patch.object(bs, "BackupService", return_value=svc):
            assert bs._cleanup_expired_backups(MagicMock()) == 5

    def test_legacy_exception_returns_legacy_days(self):
        cfg = {"backup_tiered_retention": "false", "backup_retention_days": "6"}
        svc = MagicMock()
        svc.cleanup_by_retention_days.side_effect = RuntimeError("disk")
        with patch.object(bs, "get_config", lambda k, d=None: cfg.get(k, d)), \
             patch.object(bs, "BackupService", return_value=svc):
            assert bs._cleanup_expired_backups(MagicMock()) == 6


class TestBackupApiTieredCleanup:
    def test_create_backup_uses_tiered_retention(self, client_with_mocked_auth, monkeypatch):
        from app.api.v1.system.backup import _authenticate_backup_request

        client = client_with_mocked_auth
        client.app.dependency_overrides[_authenticate_backup_request] = lambda: "admin"
        record = MagicMock()
        record.backup_id = 1
        record.file_name = "b.zip"
        record.file_path = "/tmp/b.zip"
        record.file_size = 10
        record.description = "备份"
        record.created_at = MagicMock()
        record.created_at.isoformat.return_value = "2026-12-31T00:00:00"
        svc = MagicMock()
        svc.create_backup.return_value = record
        svc.cleanup_by_tiered_retention.return_value = {"deleted": 1}
        cfg = {
            "auto_backup": "true",
            "backup_interval_days": "1",
            "backup_tiered_retention": "true",
            "backup_tier_daily_days": "7",
            "backup_tier_weekly_weeks": "4",
            "backup_tier_monthly_months": "12",
            "backup_retention_days": "7",
        }
        monkeypatch.setattr(backup_api, "get_config", lambda k, d=None: cfg.get(k, d))
        monkeypatch.setattr(backup_api, "get_backup_service", lambda db: svc)
        monkeypatch.setattr(backup_api, "_resolve_backup_target_dir", lambda req: None)
        monkeypatch.setattr(backup_api, "_resolve_auto_backup_password", lambda p: None)
        resp = client.post("/api/v1/system/backup", json={"description": "手动"})
        assert resp.status_code == 200, resp.text
        svc.cleanup_by_tiered_retention.assert_called_once_with(
            daily_days=7, weekly_weeks=4, monthly_months=12
        )
        # 三层清理删除数为 0（无日志分支）也返回成功
        svc.cleanup_by_tiered_retention.reset_mock()
        svc.cleanup_by_tiered_retention.return_value = {"deleted": 0}
        resp2 = client.post("/api/v1/system/backup", json={"description": "手动2"})
        assert resp2.status_code == 200, resp2.text
        svc.cleanup_by_tiered_retention.assert_called_once()
