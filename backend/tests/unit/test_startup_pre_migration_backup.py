"""B1：启动迁移前强制备份（fail-closed）测试。

覆盖：
- _needs_pre_migration_backup 的判定矩阵（测试环境/无业务表/已 at head/需要迁移）
- _ensure_pre_migration_backup 的成功、返回 None、抛异常、文件缺失/为空/不可读
- _run_alembic_upgrade 在需要迁移时调用备份；备份失败中止迁移（生产 fail-loud）
- 备份成功后迁移照常执行
"""
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from app import main as app_main
from app.core.config import settings


class _ConnCtx:
    def __enter__(self):
        return object()

    def __exit__(self, *exc_info):
        return False


def _patch_migration_env(current_rev="rev_old"):
    script_dir = SimpleNamespace(
        get_current_head=lambda: "rev_head",
        walk_revisions=lambda: [
            SimpleNamespace(revision="rev_head"),
            SimpleNamespace(revision="rev_old"),
        ],
    )
    migration_ctx = SimpleNamespace(get_current_revision=lambda: current_rev)
    engine = MagicMock()
    engine.connect.return_value = _ConnCtx()
    insp = SimpleNamespace(
        get_table_names=lambda: ["users", "supported_villages", "alembic_version"]
    )
    return [
        patch("alembic.script.ScriptDirectory.from_config", return_value=script_dir),
        patch("alembic.runtime.migration.MigrationContext.configure", return_value=migration_ctx),
        patch("app.core.database.engine", engine),
        patch("sqlalchemy.inspect", return_value=insp),
        patch("alembic.command.upgrade"),
        patch("alembic.command.stamp"),
    ]


@pytest.fixture()
def restore_migration_status():
    saved = dict(app_main._migration_status)
    yield
    app_main._migration_status.clear()
    app_main._migration_status.update(saved)


class TestNeedsPreMigrationBackup:
    def test_matrix(self, monkeypatch):
        monkeypatch.setattr(settings, "ENVIRONMENT", "testing", raising=False)
        assert app_main._needs_pre_migration_backup("old", "head", True, True) is False

        monkeypatch.setattr(settings, "ENVIRONMENT", "production", raising=False)
        assert app_main._needs_pre_migration_backup("old", "head", True, False) is False
        assert app_main._needs_pre_migration_backup("head", "head", True, True) is False
        assert app_main._needs_pre_migration_backup("old", "head", True, True) is True
        # stamp 分支：无 alembic_version 但有业务表 → 需要备份
        assert app_main._needs_pre_migration_backup(None, "head", False, True) is True


class TestEnsurePreMigrationBackup:
    def _record(self, path):
        return SimpleNamespace(file_path=str(path))

    def test_success(self, tmp_path):
        backup = tmp_path / "pre.zip"
        backup.write_bytes(b"zip")
        with patch("app.services.backup_service.get_backup_service") as get:
            get.return_value.create_backup.return_value = self._record(backup)
            result = app_main._ensure_pre_migration_backup()
        assert result == str(backup)

    def test_returns_none(self):
        with patch("app.services.backup_service.get_backup_service") as get:
            get.return_value.create_backup.return_value = None
            with pytest.raises(RuntimeError, match="未生成备份文件"):
                app_main._ensure_pre_migration_backup()

    def test_raises(self):
        with patch("app.services.backup_service.get_backup_service") as get:
            get.return_value.create_backup.side_effect = RuntimeError("disk full")
            with pytest.raises(RuntimeError, match="未生成备份文件") as excinfo:
                app_main._ensure_pre_migration_backup()
        msg = str(excinfo.value)
        assert "disk full" in msg
        assert "请检查磁盘余量" in msg

    def test_missing_or_empty(self, tmp_path):
        with patch("app.services.backup_service.get_backup_service") as get:
            get.return_value.create_backup.return_value = self._record(tmp_path / "missing.zip")
            with pytest.raises(RuntimeError, match="缺失或为空"):
                app_main._ensure_pre_migration_backup()

            empty = tmp_path / "empty.zip"
            empty.write_bytes(b"")
            get.return_value.create_backup.return_value = self._record(empty)
            with pytest.raises(RuntimeError, match="缺失或为空"):
                app_main._ensure_pre_migration_backup()

    def test_unreadable(self, tmp_path):
        backup = tmp_path / "unreadable.zip"
        backup.write_bytes(b"zip")
        with patch("app.services.backup_service.get_backup_service") as get, \
                patch.object(type(backup), "open", side_effect=OSError("denied")):
            get.return_value.create_backup.return_value = self._record(backup)
            with pytest.raises(RuntimeError, match="不可读"):
                app_main._ensure_pre_migration_backup()


class TestRunAlembicUpgradePreBackup:
    def test_backup_failure_aborts_migration_in_production(
        self, monkeypatch, restore_migration_status
    ):
        monkeypatch.setattr(settings, "ENVIRONMENT", "production", raising=False)
        patches = _patch_migration_env()
        try:
            for item in patches:
                item.start()
            with patch(
                "app.services.backup_service.get_backup_service"
            ) as get:
                get.return_value.create_backup.side_effect = RuntimeError("disk full")
                with pytest.raises(RuntimeError, match="启动迁移前备份失败"):
                    app_main._run_alembic_upgrade()
            assert app_main._migration_status["at_head"] is False
        finally:
            for item in reversed(patches):
                item.stop()

    def test_backup_success_then_migration_runs(
        self, monkeypatch, restore_migration_status, tmp_path
    ):
        monkeypatch.setattr(settings, "ENVIRONMENT", "production", raising=False)
        backup = tmp_path / "pre.zip"
        backup.write_bytes(b"zip")
        patches = _patch_migration_env()
        try:
            for item in patches:
                item.start()
            with patch("app.services.backup_service.get_backup_service") as get:
                get.return_value.create_backup.return_value = SimpleNamespace(file_path=str(backup))
                app_main._run_alembic_upgrade()
            assert app_main._migration_status["at_head"] is True
        finally:
            for item in reversed(patches):
                item.stop()
