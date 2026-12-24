"""v1.19.12 多数据空间：``app.utils.paths`` 空间作用域路径分支补测。

覆盖（均为既有实现的真实分支，不改被测代码）：
- ``_active_space_id`` 上下文异常回退 ``default``
- ``_non_default_root`` 非法标识 / 越界 / 与根目录相同三种拒绝路径
- ``get_space_paths("default")`` 强制默认空间布局
- ``_settings_value`` 配置读取异常回退默认值
- ``_non_default_base`` 非默认空间下 database 与其它目录分类
- ``get_backup_path`` / ``get_cache_path`` / ``get_database_path`` /
  ``get_runtime_uploads_path`` / ``get_runtime_exports_path`` 的空间分支
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.core.space_context import current_space
from app.utils import paths
from app.utils.paths import PathTraversalError

SPACE_ID = "sp_0123456789abcdef"


@pytest.fixture(autouse=True)
def _space_root(tmp_path, monkeypatch):
    """隔离空间根目录，避免触碰真实数据目录。"""
    from app.core.config import settings

    monkeypatch.setattr(settings, "SPACES_DIR", str(tmp_path / "spaces"))
    yield tmp_path


class TestActiveSpaceIdFallback:
    def test_active_space_id_falls_back_when_context_raises(self, monkeypatch):
        from app.core import space_context

        def boom():
            raise RuntimeError("context broken")

        monkeypatch.setattr(space_context, "get_current_space_id", boom)
        assert paths._active_space_id() == "default"

    def test_active_space_id_returns_context_value(self):
        with current_space(SPACE_ID):
            assert paths._active_space_id() == SPACE_ID


class TestNonDefaultRootGuards:
    @pytest.mark.parametrize("bad_id", ["", "../escape", "sp_UPPER", None])
    def test_invalid_space_id_rejected(self, bad_id):
        with pytest.raises(PathTraversalError):
            paths._non_default_root(bad_id)  # type: ignore[arg-type]

    def test_outside_root_rejected(self, monkeypatch, _space_root):
        outside = _space_root / "outside"
        target = Path(str(_space_root / "spaces" / SPACE_ID))
        orig_resolve = Path.resolve

        def fake_resolve(self, *args, **kwargs):
            if Path(self) == target:
                return outside
            return orig_resolve(self, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", fake_resolve)
        with pytest.raises(PathTraversalError):
            paths._non_default_root(SPACE_ID)

    def test_candidate_equals_root_rejected(self, monkeypatch, _space_root):
        root = paths._spaces_root()
        target = Path(str(_space_root / "spaces" / SPACE_ID))
        orig_resolve = Path.resolve

        def fake_resolve(self, *args, **kwargs):
            if Path(self) == target:
                return root
            return orig_resolve(self, *args, **kwargs)

        monkeypatch.setattr(Path, "resolve", fake_resolve)
        with pytest.raises(PathTraversalError):
            paths._non_default_root(SPACE_ID)

    def test_non_default_root_returns_contained_dir(self):
        result = paths._non_default_root(SPACE_ID)
        assert result == paths._spaces_root() / SPACE_ID


class TestSpacePathsLayout:
    def test_default_layout_even_from_non_default_context(self):
        with current_space(SPACE_ID):
            sp = paths.get_space_paths("default")
        assert sp.space_id == "default"
        assert sp.root == paths.get_app_data_dir()
        assert sp.pii_key == sp.root / "keys" / "pii.key"

    def test_non_default_layout_isolated_under_space_root(self):
        sp = paths.get_space_paths(SPACE_ID)
        assert sp.root == paths._spaces_root() / SPACE_ID
        assert sp.database == sp.root / "database" / "rural_revitalization.db"
        for attr in ("uploads", "exports", "cache", "backups"):
            assert getattr(sp, attr) == sp.root / attr


class TestSettingsValueFallback:
    def test_settings_error_returns_default(self, monkeypatch):
        from app.core import config

        class BrokenSettings:
            def __getattr__(self, name):
                raise RuntimeError("settings unavailable")

        monkeypatch.setattr(config, "settings", BrokenSettings())
        assert paths._settings_value("EXPORT_DIR", "/fallback") == "/fallback"

    def test_settings_empty_returns_default(self, monkeypatch):
        from app.core import config

        class EmptySettings:
            EXPORT_DIR = ""

        monkeypatch.setattr(config, "settings", EmptySettings())
        assert paths._settings_value("EXPORT_DIR", "/fallback") == "/fallback"


class TestScopedPathHelpers:
    """在合法的非默认空间上下文中验证各目录助手。"""

    def test_database_and_kinds_under_space(self):
        with current_space(SPACE_ID):
            assert paths._non_default_base("other") == paths._non_default_root(SPACE_ID) / "other"
            db_path = paths.get_database_path()
        assert db_path == paths._spaces_root() / SPACE_ID / "database" / "rural_revitalization.db"
        assert db_path.parent.is_dir()

    def test_backup_and_cache_scoped_variants(self):
        base = paths._spaces_root() / SPACE_ID
        with current_space(SPACE_ID):
            # sub_path 含子目录 → 自动创建父目录
            deep = paths.get_backup_path("sub/bak.zip")
            assert deep == base / "backups" / "sub" / "bak.zip"
            assert deep.parent.is_dir()
            # sub_path 直接挂在根下 → 不创建额外目录
            flat = paths.get_backup_path("flat.zip")
            assert flat == base / "backups" / "flat.zip"
            # 无 sub_path → 返回目录本身
            assert paths.get_backup_path() == base / "backups"

            deep_c = paths.get_cache_path("sub/cache.bin")
            assert deep_c == base / "cache" / "sub" / "cache.bin"
            assert deep_c.parent.is_dir()
            flat_c = paths.get_cache_path("c.bin")
            assert flat_c == base / "cache" / "c.bin"
            assert paths.get_cache_path() == base / "cache"

    def test_runtime_uploads_and_exports_scoped_variants(self):
        base = paths._spaces_root() / SPACE_ID
        with current_space(SPACE_ID):
            up_deep = paths.get_runtime_uploads_path("2026/12/a.jpg")
            assert up_deep == base / "uploads" / "2026" / "12" / "a.jpg"
            assert up_deep.parent.is_dir()
            up_flat = paths.get_runtime_uploads_path("a.jpg")
            assert up_flat == base / "uploads" / "a.jpg"
            assert paths.get_runtime_uploads_path() == base / "uploads"

            # exports 在 space 上下文走 scoped 分支（sub_path 为空 → 536 False）
            assert paths.get_runtime_exports_path() == base / "exports"

    def test_runtime_exports_default_branch_with_sub_paths(self, monkeypatch, tmp_path):
        export_root = tmp_path / "exports-root"
        from app.core.config import settings

        monkeypatch.setattr(settings, "EXPORT_DIR", str(export_root), raising=False)
        # 默认空间上下文：_non_default_base 返回 None → 走配置目录
        deep = paths.get_runtime_exports_path("sub/out.xlsx")
        assert deep == export_root / "sub" / "out.xlsx"
        assert deep.parent.is_dir()
        flat = paths.get_runtime_exports_path("out.xlsx")
        assert flat == export_root / "out.xlsx"
