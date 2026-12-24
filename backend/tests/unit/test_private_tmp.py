"""私有临时区（权限包解密中间文件）创建/删除/启动残留清理测试。"""

from __future__ import annotations

import os
import time

from app.core import private_tmp


def test_create_with_root_and_remove(tmp_path):
    root = tmp_path / "private_root"
    assert not root.exists()
    work_dir, file_path = private_tmp.create_private_temp_file(
        b"x" * 70000, root=str(root), prefix="t_", suffix=".bin"
    )
    try:
        assert file_path.read_bytes() == b"x" * 70000
        assert file_path.parent == work_dir
        assert work_dir.parent == root
        assert file_path.suffix == ".bin"
        assert file_path.name.startswith("payload")
    finally:
        private_tmp.remove_private_temp(work_dir)
    assert not work_dir.exists()

    # 文件已删除后再清理不抛异常
    private_tmp.remove_private_temp(work_dir)
    private_tmp.remove_private_temp(None)


def test_remove_uses_fallback_on_oserror(monkeypatch, tmp_path):
    target = tmp_path / "dir"
    target.mkdir()
    calls = []

    def fake_rmtree(path, ignore_errors=False):
        calls.append((str(path), ignore_errors))
        if not ignore_errors:
            raise OSError("locked")

    monkeypatch.setattr(private_tmp.shutil, "rmtree", fake_rmtree)
    private_tmp.remove_private_temp(target)
    assert calls[0][1] is False
    assert calls[1][1] is True


def test_cleanup_stale_private_tmp(monkeypatch, tmp_path):
    root = tmp_path / "stale_root"
    root.mkdir()
    old_dir = root / "old_dir"
    old_dir.mkdir()
    old_file = root / "old_file.txt"
    old_file.write_text("old", encoding="utf-8")
    fresh_file = root / "fresh.txt"
    fresh_file.write_text("fresh", encoding="utf-8")
    old_time = time.time() - 7200
    for p in (old_dir, old_file):
        os.utime(p, (old_time, old_time))

    monkeypatch.setattr(private_tmp, "_tmp_root", lambda: root)
    removed = private_tmp.cleanup_stale_private_tmp(max_age_seconds=3600)
    assert removed == 2
    assert not old_dir.exists()
    assert not old_file.exists()
    assert fresh_file.exists()


def test_cleanup_handles_iterdir_oserror_and_bad_entries(monkeypatch, tmp_path):
    class _BadRoot:
        def iterdir(self):
            raise OSError("no access")

    monkeypatch.setattr(private_tmp, "_tmp_root", lambda: _BadRoot())
    assert private_tmp.cleanup_stale_private_tmp() == 0

    # 单条目 stat 失败：忽略并继续，后续条目正常删除
    root = tmp_path / "root"
    root.mkdir()

    class _StatFail:
        def __init__(self, real):
            self._real = real

        def stat(self):
            raise OSError("gone")

        def __getattr__(self, item):
            return getattr(self._real, item)

    old = root / "old.txt"
    old.write_text("x", encoding="utf-8")
    old_time = time.time() - 7200
    os.utime(old, (old_time, old_time))

    class _RootWithBad:
        def iterdir(self):
            return [_StatFail(old), old]

    monkeypatch.setattr(private_tmp, "_tmp_root", lambda: _RootWithBad())
    assert private_tmp.cleanup_stale_private_tmp(max_age_seconds=60) == 1
    assert not old.exists()
