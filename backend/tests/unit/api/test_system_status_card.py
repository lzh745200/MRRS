# -*- coding: utf-8 -*-
"""系统当日状态卡（管理员支持能力 §1）回归测试。

覆盖三件事：
1. 9 项判定规则（ok/warn/error/unknown 边界）与 ``overall`` 优先级；
2. 单项失败只降级为 ``unknown``，不拖垮整卡；异常只出类名；
3. 仅管理员可见（403），且响应不含绝对路径 / 密钥。
"""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.api.v1.system import status_card as sc
from app.services import audit_chain_status
from app.utils.time_utils import utcnow


@pytest.fixture(autouse=True)
def _clear_chain_cache():
    audit_chain_status.reset_cache()
    yield
    audit_chain_status.reset_cache()


@pytest.fixture
def db(client):
    """内存库会话（client 夹具已把 SessionLocal 指向内存库并建表）。"""
    from app.core.database import SessionLocal

    session = SessionLocal()
    yield session
    session.close()


@pytest.fixture
def admin_user():
    return Mock(id=1, username="admin", role="admin", is_superuser=True, is_active=True)


def _override_user(client, user):
    from app.core.security import get_current_user

    client.app.dependency_overrides[get_current_user] = lambda: user
    return client


def _fake_backups(*created_ats):
    service = Mock()
    service.list_backups.return_value = [SimpleNamespace(created_at=at) for at in created_ats]
    service._query_backup_records.return_value = []
    return service


# ==================== 判定规则 ====================


class TestBackupItem:
    def test_within_24h_is_ok(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups(utcnow() - timedelta(hours=2)))
        item = sc._build_backup(db)
        assert item["level"] == "ok"
        assert item["next_step"] == ""
        assert item["action"]["route"] == "/system/backup"

    def test_3_days_is_warn(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups(utcnow() - timedelta(days=3)))
        item = sc._build_backup(db)
        assert item["level"] == "warn"
        assert "3 天前" in item["meaning"]

    def test_over_7_days_is_error(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups(utcnow() - timedelta(days=10)))
        item = sc._build_backup(db)
        assert item["level"] == "error"
        assert "10 天" in item["meaning"]

    def test_never_backed_up_is_error(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups())
        item = sc._build_backup(db)
        assert item["level"] == "error"
        assert item["value"] == "从未备份"

    def test_missing_backup_files_is_error_not_last_time_ok(self, db, monkeypatch):
        from app.models.system_config import SystemConfig

        service = _fake_backups()
        service._query_backup_records.return_value = [SimpleNamespace(key="backup_20260101_000000")]
        monkeypatch.setattr(sc, "get_backup_service", lambda _db: service)
        db.add(SystemConfig(key="last_backup_time", value=datetime.now().isoformat()))
        db.commit()
        item = sc._build_backup(db)
        assert item["level"] == "error"
        assert item["value"] == "备份文件缺失"
        assert item["evidence"]["missing_files"] == 1

    def test_falls_back_to_last_backup_time(self, db, monkeypatch):
        from app.models.system_config import SystemConfig

        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups())
        db.add(SystemConfig(key="last_backup_time", value=(datetime.now() - timedelta(hours=1)).isoformat()))
        db.commit()
        item = sc._build_backup(db)
        assert item["level"] == "ok"

    def test_invalid_last_backup_time_is_never(self, db, monkeypatch):
        from app.models.system_config import SystemConfig

        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups())
        db.add(SystemConfig(key="last_backup_time", value="not-a-date"))
        db.commit()
        item = sc._build_backup(db)
        assert item["value"] == "从未备份"

    def test_empty_last_backup_time_is_never(self, db, monkeypatch):
        from app.models.system_config import SystemConfig

        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups())
        db.add(SystemConfig(key="last_backup_time", value=""))
        db.commit()
        item = sc._build_backup(db)
        assert item["value"] == "从未备份"


class TestRestoreDrillItem:
    def test_never_is_warn(self, monkeypatch):
        monkeypatch.setattr(sc, "drill_snapshot", lambda: {"status": "never", "checked_at": None, "tables_checked": 0})
        item = sc._build_restore_drill()
        assert item["level"] == "warn"
        assert item["value"] == "尚未做过"

    @pytest.mark.parametrize("status", ["fail", "skipped_encrypted", "no_backup"])
    def test_failed_statuses_are_error(self, monkeypatch, status):
        monkeypatch.setattr(
            sc, "drill_snapshot", lambda: {"status": status, "checked_at": None, "tables_checked": 0}
        )
        item = sc._build_restore_drill()
        assert item["level"] == "error"
        assert status in item["value"]

    def test_recent_ok_is_ok(self, monkeypatch):
        monkeypatch.setattr(
            sc,
            "drill_snapshot",
            lambda: {"status": "ok_encrypted", "checked_at": utcnow().isoformat(), "tables_checked": 123},
        )
        item = sc._build_restore_drill()
        assert item["level"] == "ok"
        assert "123" in item["meaning"]

    def test_old_ok_is_warn(self, monkeypatch):
        old = (utcnow() - timedelta(days=40)).isoformat()
        monkeypatch.setattr(
            sc, "drill_snapshot", lambda: {"status": "ok", "checked_at": old, "tables_checked": 3}
        )
        item = sc._build_restore_drill()
        assert item["level"] == "warn"
        assert "40 天前" in item["value"]

    def test_missing_checked_at_is_ok(self, monkeypatch):
        monkeypatch.setattr(sc, "drill_snapshot", lambda: {"status": "ok", "checked_at": None, "tables_checked": 1})
        item = sc._build_restore_drill()
        assert item["level"] == "ok"

    def test_invalid_checked_at_is_ok(self, monkeypatch):
        monkeypatch.setattr(sc, "drill_snapshot", lambda: {"status": "ok", "checked_at": "bad", "tables_checked": 1})
        item = sc._build_restore_drill()
        assert item["level"] == "ok"

    def test_days_since_empty_is_none(self):
        assert sc._days_since("") is None
        assert sc._days_since(None) is None


class TestDiskItem:
    def _patch_space(self, monkeypatch, free_gb):
        free_mb = int(free_gb * 1024)
        monkeypatch.setattr(
            sc,
            "check_disk_space",
            lambda min_mb=0, path=None: {
                "free_mb": free_mb,
                "total_mb": free_mb * 2,
                "sufficient": free_mb >= min_mb,
                "path": path or "",
            },
        )

    def test_below_1gb_is_error(self, monkeypatch):
        self._patch_space(monkeypatch, 0.4)
        item = sc._build_disk()
        assert item["level"] == "error"
        assert "500MB" in item["meaning"]

    def test_between_500mb_and_1gb_is_warn_not_error(self, monkeypatch):
        self._patch_space(monkeypatch, 0.5)
        item = sc._build_disk()
        assert item["level"] == "warn"
        assert "500MB" not in item["meaning"]

    def test_3gb_is_warn(self, monkeypatch):
        self._patch_space(monkeypatch, 3)
        item = sc._build_disk()
        assert item["level"] == "warn"

    def test_10gb_is_ok(self, monkeypatch):
        self._patch_space(monkeypatch, 10)
        item = sc._build_disk()
        assert item["level"] == "ok"
        assert item["action"] is None

    def test_probes_database_and_backup_target_with_same_threshold(self, monkeypatch):
        seen = []

        def probe(min_mb=0, path=None):
            seen.append((min_mb, path))
            return {"free_mb": 20 * 1024, "total_mb": 40 * 1024, "sufficient": True, "path": path}

        monkeypatch.setattr(sc, "check_disk_space", probe)
        assert sc._build_disk()["level"] == "ok"
        assert len(seen) == 2
        assert all(min_mb == sc.BACKUP_MIN_FREE_MB for min_mb, _ in seen)

    def test_configured_backup_target_dir_is_probed(self, db, monkeypatch):
        from app.models.system_config import SystemConfig

        db.add(SystemConfig(key="backup_target_dir", value="X:/custom-backup"))
        db.commit()
        seen = []

        def probe(min_mb=0, path=None):
            seen.append(path)
            return {"free_mb": 20 * 1024, "total_mb": 40 * 1024, "sufficient": True, "path": path}

        monkeypatch.setattr(sc, "check_disk_space", probe)
        assert sc._build_disk(db)["level"] == "ok"
        assert "X:/custom-backup" in seen

    def test_empty_backup_target_dir_falls_back_to_default(self, db, monkeypatch):
        from app.models.system_config import SystemConfig

        db.add(SystemConfig(key="backup_target_dir", value=""))
        db.commit()
        seen = []

        def probe(min_mb=0, path=None):
            seen.append(path)
            return {"free_mb": 20 * 1024, "total_mb": 40 * 1024, "sufficient": True, "path": path}

        monkeypatch.setattr(sc, "check_disk_space", probe)
        assert sc._build_disk(db)["level"] == "ok"
        assert all(path for path in seen)
        assert "X:/custom-backup" not in seen

    def test_both_disk_probes_failed_raises(self, monkeypatch):
        monkeypatch.setattr(
            sc, "check_disk_space", lambda min_mb=0, path=None: {"free_mb": -1, "sufficient": False}
        )
        with pytest.raises(RuntimeError, match="磁盘空间检测失败"):
            sc._build_disk()


class TestPiiKeyItem:
    def test_no_decrypt_failures_is_ok(self, monkeypatch):
        monkeypatch.setattr(sc, "key_fingerprint", lambda: "0123456789abcdef")
        monkeypatch.setattr(sc, "decrypt_failure_stats", lambda: {"distinct_values": 0, "distinct_capped": False})
        item = sc._build_pii_key()
        assert item["level"] == "ok"
        assert item["value"] == "0123…cdef"

    def test_decrypt_failures_is_error(self, monkeypatch):
        monkeypatch.setattr(sc, "key_fingerprint", lambda: "0123456789abcdef")
        monkeypatch.setattr(
            sc,
            "decrypt_failure_stats",
            lambda: {"distinct_values": 3, "distinct_capped": True, "last_seen": "2026-12-27T00:00:00+00:00"},
        )
        item = sc._build_pii_key()
        assert item["level"] == "error"
        assert "3 个" in item["value"]
        assert item["evidence"]["distinct_capped"] is True


class TestAuditChainItem:
    def _status(self, ok=True, broken_id=None, rows=5):
        return {"ok": ok, "broken_id": broken_id, "rows_checked": rows, "checked_at": "t"}

    def test_broken_chain_is_error(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_chain_status", lambda _db: self._status(ok=False, broken_id=7))
        item = sc._build_audit_chain(db)
        assert item["level"] == "error"
        assert "id=7" in item["meaning"]

    def test_legacy_chain_off_is_warn(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_chain_status", lambda _db: self._status())
        monkeypatch.setattr(sc.settings, "AUDIT_CHAIN_ENABLED", False)
        monkeypatch.setattr(sc.settings, "AUDIT_LEGACY_CLEANUP_FROZEN", True)
        item = sc._build_audit_chain(db)
        assert item["level"] == "warn"
        assert "冻结" in item["meaning"]

    def test_legacy_chain_on_is_ok(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_chain_status", lambda _db: self._status())
        monkeypatch.setattr(sc.settings, "AUDIT_CHAIN_ENABLED", True)
        monkeypatch.setattr(sc.settings, "AUDIT_LEGACY_CLEANUP_FROZEN", False)
        item = sc._build_audit_chain(db)
        assert item["level"] == "ok"
        assert "未冻结" in item["meaning"]


class TestSchemaVersionItem:
    def test_unknown_when_startup_not_done(self, db, monkeypatch):
        monkeypatch.setattr("app.main._migration_status", {"at_head": None, "head": "h"})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: None)
        assert sc._build_schema_version(db)["level"] == "unknown"

    def test_at_head_with_current_rev(self, db, monkeypatch):
        monkeypatch.setattr("app.main._migration_status", {"at_head": True, "head": "h"})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: "rev1")
        item = sc._build_schema_version(db)
        assert item["level"] == "ok"
        assert "rev1" in item["value"]

    def test_at_head_without_current_uses_head(self, db, monkeypatch):
        monkeypatch.setattr("app.main._migration_status", {"at_head": True, "head": "h"})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: None)
        assert "h" in sc._build_schema_version(db)["value"]

    def test_at_head_without_any_rev(self, db, monkeypatch):
        monkeypatch.setattr("app.main._migration_status", {"at_head": True, "head": None})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: None)
        assert "未知" in sc._build_schema_version(db)["value"]

    def test_lagging_shows_count(self, db, monkeypatch):
        monkeypatch.setattr("app.main._migration_status", {"at_head": False, "head": "h"})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: "c")
        monkeypatch.setattr(sc, "_migration_lag", lambda _c, _h: 2)
        item = sc._build_schema_version(db)
        assert item["level"] == "error"
        assert item["value"] == "落后 2 个版本"

    def test_lagging_without_count(self, db, monkeypatch):
        monkeypatch.setattr("app.main._migration_status", {"at_head": False, "head": "h"})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: "c")
        monkeypatch.setattr(sc, "_migration_lag", lambda _c, _h: None)
        assert sc._build_schema_version(db)["value"] == "落后于程序版本"


class TestMigrationLag:
    def test_missing_args(self):
        assert sc._migration_lag(None, "h") is None
        assert sc._migration_lag("c", None) is None

    def test_real_chain(self):
        from alembic.script import ScriptDirectory

        script = ScriptDirectory(str(sc._ALEMBIC_DIR))
        head = script.get_heads()[0]
        revs = list(script.walk_revisions())
        assert sc._migration_lag(head, head) == 0
        assert sc._migration_lag(revs[0].down_revision, head) == 1

    def test_unknown_revision_is_none(self):
        assert sc._migration_lag("not-a-rev", "also-not") is None

    def test_missing_alembic_dir_is_none(self, tmp_path, monkeypatch):
        monkeypatch.setattr(sc, "_ALEMBIC_DIR", tmp_path / "nope")
        assert sc._migration_lag("a", "b") is None


class TestCurrentRevision:
    class _FakeDb:
        def __init__(self, row):
            self._row = row

        def execute(self, _stmt):
            row = self._row
            return SimpleNamespace(first=lambda: row)

    def test_returns_value(self):
        assert sc._current_revision(self._FakeDb(("abc",))) == "abc"

    def test_none_row(self):
        assert sc._current_revision(self._FakeDb(None)) is None

    def test_empty_value(self):
        assert sc._current_revision(self._FakeDb((None,))) is None


class TestBackupVolumeItem:
    def test_unknown(self, monkeypatch):
        monkeypatch.setattr(sc, "backups_share_volume_with_database", lambda _a, _b: None)
        assert sc._build_backup_volume()["level"] == "unknown"

    def test_same_volume_is_warn(self, monkeypatch):
        monkeypatch.setattr(sc, "backups_share_volume_with_database", lambda _a, _b: True)
        assert sc._build_backup_volume()["level"] == "warn"

    def test_different_volume_is_ok(self, monkeypatch):
        monkeypatch.setattr(sc, "backups_share_volume_with_database", lambda _a, _b: False)
        assert sc._build_backup_volume()["level"] == "ok"


class TestClockItem:
    def test_warning(self, monkeypatch):
        monkeypatch.setattr(sc, "clock_health", lambda: {"status": "warning", "behind_days": 3})
        item = sc._build_clock()
        assert item["level"] == "warn"
        assert "3 天" in item["value"]

    def test_ok(self, monkeypatch):
        monkeypatch.setattr(sc, "clock_health", lambda: {"status": "ok", "behind_days": 0})
        assert sc._build_clock()["level"] == "ok"

    def test_unknown(self, monkeypatch):
        monkeypatch.setattr(sc, "clock_health", lambda: {"status": "unknown", "behind_days": None})
        assert sc._build_clock()["level"] == "unknown"


class TestMaintenanceItem:
    def test_active(self, monkeypatch):
        monkeypatch.setattr(sc, "maintenance_status", lambda: {"active": True, "since": "2026-12-27T00:00:00"})
        item = sc._build_maintenance()
        assert item["level"] == "warn"
        assert item["action"]["route"] == "/system/tasks"

    def test_inactive(self, monkeypatch):
        monkeypatch.setattr(sc, "maintenance_status", lambda: {"active": False})
        assert sc._build_maintenance()["level"] == "ok"


# ==================== 聚合与降级 ====================


class TestOverallAndDegrade:
    def test_overall_priority(self):
        assert sc._overall([{"level": "ok"}]) == "ok"
        assert sc._overall([{"level": "ok"}, {"level": "unknown"}]) == "unknown"
        assert sc._overall([{"level": "unknown"}, {"level": "warn"}]) == "warn"
        assert sc._overall([{"level": "warn"}, {"level": "error"}]) == "error"

    def test_safe_item_degrades_with_error_type(self):
        def boom():
            raise RuntimeError("x")

        item = sc._safe_item("clock", "系统时钟", boom)
        assert item["level"] == "unknown"
        assert item["value"] == "暂时取不到"
        assert item["evidence"] == {"error_type": "RuntimeError"}
        assert item["action"] is None

    def test_collect_has_nine_items_in_order(self, db, monkeypatch):
        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups())
        monkeypatch.setattr(sc, "drill_snapshot", lambda: {"status": "never"})
        monkeypatch.setattr(
            sc,
            "check_disk_space",
            lambda min_mb=0, path=None: {"free_mb": 10 * 1024, "total_mb": 20 * 1024, "sufficient": True, "path": path},
        )
        monkeypatch.setattr(sc, "key_fingerprint", lambda: "0123456789abcdef")
        monkeypatch.setattr(sc, "decrypt_failure_stats", lambda: {"distinct_values": 0})
        monkeypatch.setattr(sc, "backups_share_volume_with_database", lambda _a, _b: False)
        monkeypatch.setattr(sc, "clock_health", lambda: {"status": "ok"})
        monkeypatch.setattr(sc, "maintenance_status", lambda: {"active": False})
        monkeypatch.setattr("app.main._migration_status", {"at_head": True, "head": "h"})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: "h")
        card = sc.collect_status_card(db)
        assert [item["key"] for item in card["items"]] == list(sc.ITEM_KEYS)
        assert card["overall"] == "error"  # backup 从未备份
        assert card["generated_at"].endswith("+00:00")

    def test_one_broken_item_does_not_break_card(self, db, monkeypatch):
        def boom(_db=None):
            raise ValueError("disk gone")

        monkeypatch.setattr(sc, "get_backup_service", lambda _db: _fake_backups())
        monkeypatch.setattr(sc, "drill_snapshot", lambda: {"status": "never"})
        monkeypatch.setattr(sc, "_build_disk", boom)
        monkeypatch.setattr(sc, "key_fingerprint", lambda: "0123456789abcdef")
        monkeypatch.setattr(sc, "decrypt_failure_stats", lambda: {"distinct_values": 0})
        monkeypatch.setattr(sc, "backups_share_volume_with_database", lambda _a, _b: False)
        monkeypatch.setattr(sc, "clock_health", lambda: {"status": "ok"})
        monkeypatch.setattr(sc, "maintenance_status", lambda: {"active": False})
        monkeypatch.setattr("app.main._migration_status", {"at_head": True, "head": "h"})
        monkeypatch.setattr(sc, "_current_revision", lambda _db: "h")
        card = sc.collect_status_card(db)
        disk = next(item for item in card["items"] if item["key"] == "disk")
        assert disk["level"] == "unknown"
        assert disk["evidence"] == {"error_type": "ValueError"}
        assert len(card["items"]) == 9


# ==================== 端点 ====================


class TestStatusCardEndpoint:
    def test_requires_admin(self, client):
        user = Mock(id=2, username="u", role="user", is_superuser=False, is_active=True)
        resp = _override_user(client, user).get("/api/v1/system/status-card")
        assert resp.status_code == 403

    def test_returns_nine_items(self, client, admin_user):
        _override_user(client, admin_user)
        resp = client.get("/api/v1/system/status-card")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["overall"] in {"ok", "warn", "error", "unknown"}
        assert [item["key"] for item in data["items"]] == list(sc.ITEM_KEYS)
        for item in data["items"]:
            assert set(item) == {"key", "label", "level", "value", "meaning", "next_step", "action", "evidence"}
            assert item["level"] in {"ok", "warn", "error", "unknown"}
            assert item["meaning"]
