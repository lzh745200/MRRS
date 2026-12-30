"""数据同步服务单元测试 (100% coverage)"""
import hashlib
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import HTTPException


@pytest.fixture
def service():
    with patch("app.utils.paths.get_app_data_dir") as mock_dir:
        mock_dir.return_value = Path("/tmp/test_sync")
        with patch("pathlib.Path.mkdir"):
            from app.services.data_sync_service import DataSyncService
            svc = DataSyncService()
            svc.logger = MagicMock()
            svc.sync_dir = Path("/tmp/test_sync")
            yield svc


@pytest.fixture
def mock_db():
    with patch("app.services.data_sync_service.get_db") as m:
        db = MagicMock(name="db_session")
        m.return_value = iter([db])
        yield db


@pytest.fixture
def service_with_db(service, mock_db):
    service._db = mock_db
    yield service, mock_db


class MockRow:
    def __init__(self, **kwargs):
        self._mapping = kwargs
        self._keys = list(kwargs.keys())
        for k, v in kwargs.items():
            setattr(self, k, v)

    def keys(self):
        return self._keys

    def __iter__(self):
        return iter(self._mapping.values())

    def __getitem__(self, key):
        return self._mapping[key]


class TestExportConfig:
    def test_defaults(self):
        from app.services.data_sync_service import ExportConfig
        cfg = ExportConfig()
        assert cfg.since is None
        assert cfg.modules is None
        assert cfg.include_files is False
        assert cfg.user_id is None
        assert cfg.user_name is None


class TestDataSyncService:
    # ===================== _get_db_context =====================
    def test_get_db_context_normal(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with service._get_db_context() as db_out:
                assert db_out is db
            db.close.assert_called_once()

    def test_get_db_context_close_error(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            db.close.side_effect = Exception("close fail")
            mock_get_db.return_value = iter([db])
            with service._get_db_context():
                pass
            service.logger.error.assert_called_with("关闭数据库连接失败: close fail")

    # ===================== export_incremental =====================
    @pytest.mark.asyncio
    async def test_export_incremental_success(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data") as mock_export:
                mock_export.return_value = [{"id": 1, "name": "test"}]
                with patch.object(service, "_save_export_package") as mock_save:
                    pkg_path = Path("/tmp/test_sync/export_20240101_120000.zip")
                    mock_save.return_value = pkg_path
                    with patch.object(Path, "exists", return_value=True):
                        with patch.object(Path, "stat") as ms:
                            ms.return_value.st_size = 1024
                            from datetime import datetime, timezone
                            from app.services.data_sync_service import ExportConfig
                            config = ExportConfig(
                                since=datetime(2024, 1, 1, tzinfo=timezone.utc),
                                modules=["supported_villages"], user_id=1, user_name="admin",
                            )
                            result = service.export_incremental(config)
                            assert result["success"] is True
                            assert "errors" not in result
                            assert result["success"] is True
                            assert result["total_records"] == 1

    @pytest.mark.asyncio
    async def test_export_incremental_skip_unknown_table(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data") as mock_export:
                with patch.object(service, "_save_export_package") as mock_save:
                    mock_save.return_value = Path("/tmp/fake.zip")
                    with patch.object(Path, "exists", return_value=True):
                        with patch.object(Path, "stat") as ms:
                            ms.return_value.st_size = 0
                            from app.services.data_sync_service import ExportConfig
                            config = ExportConfig(modules=["unknown_table"])
                            result = service.export_incremental(config)
                            # W2-T1：未知表被过滤，不产生错误
                            assert mock_export.assert_not_called() is None
                            assert result["success"] is True

    @pytest.mark.asyncio
    async def test_export_incremental_export_table_error(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data") as mock_export:
                mock_export.side_effect = Exception("export fail")
                with patch.object(service, "_save_export_package") as mock_save:
                    pkg_path = Path("/tmp/test_sync/pkg.zip")
                    mock_save.return_value = pkg_path
                    with patch.object(Path, "exists", return_value=True):
                        with patch.object(Path, "stat") as ms:
                            ms.return_value.st_size = 100
                            from app.services.data_sync_service import ExportConfig
                            config = ExportConfig(since=None, modules=["supported_villages"])
                            result = service.export_incremental(config)
                            # W2-T1 新契约：异常显式上报
                            assert result["success"] is False
                            assert "supported_villages" in result["errors"]

    @pytest.mark.asyncio
    async def test_export_incremental_report_ledger_truncation_is_reported(self, service):
        """台账截断必须进导出结果/同步日志，不能只写日志后仍报成功。"""
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data", return_value=[]):
                def _mark_truncated(_db):
                    service._last_report_ledger_meta = {
                        "limit": 2,
                        "total": 3,
                        "exported": 2,
                        "truncated": True,
                    }
                    return []

                with patch.object(
                    service, "_export_report_ledger", side_effect=_mark_truncated
                ):
                    with patch.object(service, "_save_export_package") as mock_save:
                        mock_save.return_value = Path("/tmp/test_sync/truncated.zip")
                        with patch.object(Path, "exists", return_value=True):
                            with patch.object(Path, "stat") as ms:
                                ms.return_value.st_size = 10
                                from app.services.data_sync_service import ExportConfig
                                result = service.export_incremental(
                                    ExportConfig(since=None, modules=[])
                                )

        assert result["success"] is False
        assert "上报台账共 3 条" in result["errors"]["report_ledger"]
        assert "仅导出前 2 条" in result["errors"]["report_ledger"]

    @pytest.mark.asyncio
    async def test_export_incremental_failure_status_is_committed(self, service):
        """部分表导出失败时，sync_log.status="failed" 必须真正提交（不得随 close 回滚）。"""
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            added_logs = []
            committed_statuses = []

            def _capture_add(obj):
                added_logs.append(obj)
                # commit 时快照状态，证明 failed 是在提交前写入的
                db.commit.side_effect = lambda: committed_statuses.append(obj.status)

            db.add.side_effect = _capture_add

            with patch.object(service, "_export_table_data") as mock_export:
                mock_export.side_effect = Exception("export fail")
                with patch.object(service, "_save_export_package") as mock_save:
                    mock_save.return_value = Path("/tmp/test_sync/pkg_fail.zip")
                    with patch.object(Path, "exists", return_value=True):
                        with patch.object(Path, "stat") as ms:
                            ms.return_value.st_size = 100
                            from app.services.data_sync_service import ExportConfig
                            result = service.export_incremental(
                                ExportConfig(since=None, modules=["supported_villages"])
                            )

            assert result["success"] is False
            assert added_logs and added_logs[0].status == "failed"
            assert "failed" in committed_statuses, (
                "失败状态必须在方法返回前提交：否则 _get_db_context 的 close() 会隐式回滚，"
                "部分失败的导出在 sync_logs 永久记为 completed"
            )

    @pytest.mark.asyncio
    async def test_export_incremental_general_exception(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            mock_get_db.side_effect = Exception("big fail")
            from app.services.data_sync_service import ExportConfig
            from app.core.error_handler import BusinessLogicError
            with pytest.raises(BusinessLogicError, match="数据导出失败"):
                service.export_incremental(ExportConfig())

    # ===================== _export_table_data =====================
    @pytest.mark.asyncio
    async def test_export_table_data_with_since(self, service):
        db = MagicMock()
        result_mock = MagicMock()
        result_mock.fetchall.return_value = [(1, "village")]
        result_mock.keys.return_value = ["id", "name"]
        db.execute.return_value = result_mock
        from datetime import datetime, timezone
        records = service._export_table_data(db, "supported_villages", since=datetime(2024, 1, 1, tzinfo=timezone.utc))
        assert len(records) == 1

    @pytest.mark.asyncio
    async def test_export_table_data_without_since(self, service):
        db = MagicMock()
        result_mock = MagicMock()
        result_mock.fetchall.return_value = [(1, "test")]
        result_mock.keys.return_value = ["id", "name"]
        db.execute.return_value = result_mock
        records = service._export_table_data(db, "supported_villages")
        assert len(records) == 1

    @pytest.mark.asyncio
    async def test_export_table_data_with_datetime(self, service):
        db = MagicMock()
        from datetime import datetime, timezone
        dt_val = datetime(2024, 6, 15, tzinfo=timezone.utc)
        result_mock = MagicMock()
        result_mock.fetchall.return_value = [(1, dt_val)]
        result_mock.keys.return_value = ["id", "created_at"]
        db.execute.return_value = result_mock
        records = service._export_table_data(db, "supported_villages")
        assert records[0]["created_at"] == dt_val.isoformat()

    @pytest.mark.asyncio
    async def test_export_table_data_with_bytes(self, service):
        db = MagicMock()
        result_mock = MagicMock()
        result_mock.fetchall.return_value = [(1, b"\x00\x01\x02")]
        result_mock.keys.return_value = ["id", "data"]
        db.execute.return_value = result_mock
        records = service._export_table_data(db, "supported_villages")
        assert records[0]["data"] == b"\x00\x01\x02".hex()

    @pytest.mark.asyncio
    async def test_export_table_data_exception(self, service):
        """W2-T1 新契约：导出异常向上传播，不再吞成空列表。"""
        db = MagicMock()
        db.execute.side_effect = Exception("query fail")
        with pytest.raises(Exception, match="query fail"):
            service._export_table_data(db, "supported_villages")

    @pytest.mark.asyncio
    async def test_export_table_data_invalid_table_name(self, service):
        """W2-T1 新契约：非法表名异常向上传播。"""
        db = MagicMock()
        with patch.object(service, "_validate_table_name", side_effect=ValueError("invalid")):
            with pytest.raises(ValueError, match="invalid"):
                service._export_table_data(db, "bad table")

    # ===================== _save_export_package =====================
    @pytest.mark.asyncio
    async def test_save_export_package(self, service):
        with patch("zipfile.ZipFile") as mock_zip:
            m = MagicMock()
            mock_zip.return_value.__enter__ = MagicMock(return_value=m)
            mock_zip.return_value.__exit__ = MagicMock()
            pkg_path = service._save_export_package({"key": "val"}, "test_pkg", False)
            m.open.assert_called_once_with("data.json", "w")
            m.writestr.assert_not_called()
            assert str(pkg_path).endswith(".zip")

    @pytest.mark.asyncio
    async def test_save_export_package_with_files(self, service):
        with patch("zipfile.ZipFile") as mock_zip:
            m = MagicMock()
            mock_zip.return_value.__enter__ = MagicMock(return_value=m)
            mock_zip.return_value.__exit__ = MagicMock()
            with patch("app.utils.paths.get_runtime_uploads_path") as mock_uploads:
                up = MagicMock(spec=Path)
                up.exists.return_value = True
                up.resolve.return_value = up
                file_item = MagicMock(spec=Path)
                file_item.is_file.return_value = True
                file_item.resolve.return_value = file_item
                file_item.relative_to.return_value = Path("uploads/photo.jpg")
                up.rglob.return_value = [file_item]
                mock_uploads.return_value = up
                pkg_path = service._save_export_package({"key": "val"}, "test_files", True)
                m.open.assert_called_once_with("data.json", "w")
                m.writestr.assert_not_called()
                m.write.assert_called_once()
                assert str(pkg_path).endswith(".zip")

    @pytest.mark.asyncio
    async def test_save_export_package_skip_unsafe(self, service):
        with patch("zipfile.ZipFile") as mock_zip:
            m = MagicMock()
            mock_zip.return_value.__enter__ = MagicMock(return_value=m)
            mock_zip.return_value.__exit__ = MagicMock()
            with patch("app.utils.paths.get_runtime_uploads_path") as mock_uploads:
                up = MagicMock(spec=Path)
                unsafe_file = MagicMock(spec=Path)
                unsafe_file.is_file.return_value = True
                unsafe_file.resolve.side_effect = ValueError("outside")
                up.exists.return_value = True
                up.resolve.return_value = up
                up.rglob.return_value = [unsafe_file]
                mock_uploads.return_value = up
                service._save_export_package({"key": "val"}, "test_unsafe", True)
                m.write.assert_not_called()
                service.logger.warning.assert_called_once()

    @pytest.mark.asyncio
    async def test_save_export_package_uploads_not_exists(self, service):
        with patch("zipfile.ZipFile") as mock_zip:
            m = MagicMock()
            mock_zip.return_value.__enter__ = MagicMock(return_value=m)
            mock_zip.return_value.__exit__ = MagicMock()
            with patch("app.utils.paths.get_runtime_uploads_path") as mock_uploads:
                up = MagicMock(spec=Path)
                up.exists.return_value = False
                mock_uploads.return_value = up
                service._save_export_package({"key": "val"}, "test_noupload", True)
                m.open.assert_called_once_with("data.json", "w")
                m.writestr.assert_not_called()
                m.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_save_export_package_streams_json_without_whole_payload_dump(self, tmp_path):
        """真实 ZIP 校验：data.json 分块写入，且不再调用整包 json.dumps。

        旧实现的 ``json.dumps(export_data)`` 会先构造完整 JSON 字符串再复制成
        bytes，大包时峰值内存≈记录对象+字符串+字节三份。这里用「调用 dumps 即
        失败」的哨兵证明已改为 JSONEncoder.iterencode 流式写入，同时断言
        ZIP 成员内容仍可正常解析（包格式兼容）。
        """
        import zipfile

        from app.services.data_sync_service import DataSyncService

        svc = object.__new__(DataSyncService)
        svc.sync_dir = tmp_path
        svc.logger = MagicMock()
        payload = {"tables": {"supported_villages": [{"name": "帮扶村·甲"}]}, "n": 1}

        with patch(
            "app.services.data_sync_service.json.dumps",
            side_effect=AssertionError("不应整包 json.dumps"),
        ):
            pkg_path = svc._save_export_package(payload, "stream_pkg", False)

        with zipfile.ZipFile(pkg_path) as zf:
            assert json.loads(zf.read("data.json").decode("utf-8")) == payload

    # ===================== import_package =====================
    @pytest.mark.asyncio
    async def test_import_package_success(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.get_db") as mock_get_db:
                db = MagicMock()
                mock_get_db.return_value = iter([db])
                with patch.object(service, "_load_import_package", new_callable=AsyncMock) as mock_load:
                    mock_load.return_value = {
                        "export_info": {"package_name": "test_export"},
                        "data": {"supported_villages": [{"id": 1, "name": "v1"}]},
                    }
                    with patch.object(service, "_import_table_data", new_callable=AsyncMock) as mock_imp:
                        mock_imp.return_value = {"total": 1, "success": 1, "failed": 0, "conflicts": []}
                        result = await service.import_package("/tmp/test.zip", strategy="skip", user_id=1, user_name="admin")
                        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_import_package_file_not_exists(self, service):
        from app.core.error_handler import BusinessLogicError
        with pytest.raises(BusinessLogicError, match="数据包文件不存在"):
            await service.import_package("/tmp/nonexistent.zip")

    @pytest.mark.asyncio
    async def test_import_package_invalid_format(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch.object(service, "_load_import_package", new_callable=AsyncMock) as mock_load:
                mock_load.return_value = {}
                from app.core.error_handler import BusinessLogicError
                with pytest.raises(BusinessLogicError, match="数据包格式错误"):
                    await service.import_package("/tmp/test.zip")

    @pytest.mark.asyncio
    async def test_import_package_table_not_in_syncable(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.get_db") as mock_get_db:
                db = MagicMock()
                mock_get_db.return_value = iter([db])
                with patch.object(service, "_load_import_package", new_callable=AsyncMock) as mock_load:
                    mock_load.return_value = {"export_info": {}, "data": {"unknown_table": [{"id": 1}]}}
                    with patch.object(service, "_import_table_data", new_callable=AsyncMock) as mock_imp:
                        result = await service.import_package("/tmp/test.zip")
                        mock_imp.assert_not_called()
                        assert result["success"] is True

    @pytest.mark.asyncio
    async def test_import_package_table_import_error(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.get_db") as mock_get_db:
                db = MagicMock()
                mock_get_db.return_value = iter([db])
                with patch.object(service, "_load_import_package", new_callable=AsyncMock) as mock_load:
                    mock_load.return_value = {"export_info": {}, "data": {"supported_villages": [{"id": 1}]}}
                    with patch.object(service, "_import_table_data", new_callable=AsyncMock) as mock_imp:
                        mock_imp.side_effect = Exception("import error")
                        result = await service.import_package("/tmp/test.zip")
                        assert len(result["errors"]) == 1
                        assert result["success"] is False

    @pytest.mark.asyncio
    async def test_import_package_general_exception(self, service):
        with patch.object(service, "_load_import_package", new_callable=AsyncMock) as mock_load:
            mock_load.side_effect = Exception("big fail")
            from app.core.error_handler import BusinessLogicError
            with pytest.raises(BusinessLogicError, match="数据导入失败"):
                await service.import_package("/tmp/test.zip")

    # ===================== _load_import_package =====================
    # 注意：`tmp_path` 必须排在这些用例的**第一个**夹具参数位。
    # `service` 夹具在整个用例期间 patch 了 `pathlib.Path.mkdir`，
    # 若它先于 tmp_path 实例化，pytest 建临时目录会静默失败（E FileNotFoundError: .lock）。
    @pytest.mark.asyncio
    async def test_load_import_package_success(self, tmp_path, service):
        """真实 zip 走完整链路（R18 后续：改走 read_zip_member + 解压体积闸门）。"""
        import zipfile

        pkg = tmp_path / "pkg.zip"
        with zipfile.ZipFile(pkg, "w") as zf:
            zf.writestr("data.json", json.dumps({"key": "val"}))
        assert await service._load_import_package(pkg) == {"key": "val"}

    @pytest.mark.asyncio
    async def test_load_import_package_failure(self, service):
        with patch("zipfile.ZipFile") as mock_zip:
            mock_zip.side_effect = Exception("bad zip")
            result = await service._load_import_package(Path("/tmp/test_pkg.zip"))
            assert result == {}

    @pytest.mark.asyncio
    async def test_load_import_package_missing_member(self, tmp_path, service):
        """缺 data.json 时 KeyError 落入兜底，仍返回空包（既有语义不变）。"""
        import zipfile

        pkg = tmp_path / "nodata.zip"
        with zipfile.ZipFile(pkg, "w") as zf:
            zf.writestr("other.json", "{}")
        assert await service._load_import_package(pkg) == {}

    @pytest.mark.asyncio
    async def test_load_import_package_bomb_413_propagates(
        self, tmp_path, service, monkeypatch
    ):
        """压缩炸弹：解压后超限必须抛 413 透传。

        守护重点：闸门异常**不能**被 "except Exception → return {}" 吞掉 ——
        一旦吞掉，调用方只看到"数据包格式错误"，超限真因被完全掩盖。
        """
        import zipfile

        import app.services.data_sync_service as mod

        monkeypatch.setattr(mod, "_MAX_DATA_PACKAGE_UNCOMPRESSED_BYTES", 10)
        pkg = tmp_path / "bomb.zip"
        with zipfile.ZipFile(pkg, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("data.json", json.dumps({"blob": "x" * 5000}))

        with pytest.raises(HTTPException) as ei:
            await service._load_import_package(pkg)
        assert ei.value.status_code == 413

    @pytest.mark.asyncio
    async def test_load_import_package_runs_off_event_loop(self, tmp_path, service):
        """解析必须派发到 worker 线程：否则大包导入会阻塞整个事件循环。"""
        import threading
        import zipfile

        pkg = tmp_path / "pkg2.zip"
        with zipfile.ZipFile(pkg, "w") as zf:
            zf.writestr("data.json", json.dumps({"k": 1}))

        seen = {}
        real = service._read_import_package_sync

        def spy(path):
            seen["thread"] = threading.current_thread().name
            return real(path)

        with patch.object(service, "_read_import_package_sync", side_effect=spy):
            assert await service._load_import_package(pkg) == {"k": 1}
        assert seen["thread"] != threading.current_thread().name

    @pytest.mark.asyncio
    async def test_import_package_propagates_uncompressed_413(self, tmp_path, service):
        """`import_package` 必须原样透传解析层的 413（不被降级成 400）。"""
        pkg = tmp_path / "p.zip"
        pkg.write_bytes(b"pk")
        with patch.object(
            service,
            "_load_import_package",
            new_callable=AsyncMock,
            side_effect=HTTPException(status_code=413, detail="压缩包解压后体积超过限制（1024MB）"),
        ):
            with pytest.raises(HTTPException) as ei:
                await service.import_package(str(pkg))
        assert ei.value.status_code == 413

    # ===================== _import_table_data =====================
    @pytest.mark.asyncio
    async def test_import_skip_existing(self, service):
        db = MagicMock()
        existing = MagicMock()
        existing.keys.return_value = ["id", "name"]
        db.execute.return_value.fetchone.return_value = existing
        result = await service._import_table_data(db, "supported_villages", [{"id": 1}], "skip", 1)
        # skip 表示没有写入：success=0、skipped=1，不能把跳过行伪装成成功。
        assert result["success"] == 0
        assert result["skipped"] == 1
        db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_import_merge_existing_updates_when_newer(self, service):
        """merge 策略必须真的合并 —— 前端数据同步页**默认策略就是 merge**。

        历史缺陷：`_import_table_data` 只有 skip/overwrite/manual 三个分支且无 else
        兜底，merge 落到"什么都不做"：既不更新、也不计 success/failed/conflicts，
        接口却返回"导入成功"（且 total != success + failed）。本用例在旧实现下
        ``result["success"]`` 为 0，必然失败 —— 用于锁住修复。
        """

        class _Row:
            """模拟 raw text() 查询返回的行（SQLAlchemy 2.0 Row 暴露 `_mapping`）。"""

            def __init__(self, data):
                self._mapping = data

        db = MagicMock()
        db.execute.return_value.fetchone.return_value = _Row(
            {"id": 1, "updated_at": "2024-01-01 00:00:00"}
        )
        with patch.object(service, "_update_record", new_callable=AsyncMock) as upd:
            result = await service._import_table_data(
                db,
                "supported_villages",
                [{"id": 1, "updated_at": "2024-06-01T00:00:00"}],
                "merge",
                1,
            )
        assert result["success"] == 1
        assert result["updated"] == 1
        upd.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_import_merge_keeps_newer_local(self, service):
        """本地记录更新时不覆盖，但仍计入 success，保证计数平衡。"""

        class _Row:
            def __init__(self, data):
                self._mapping = data

        db = MagicMock()
        db.execute.return_value.fetchone.return_value = _Row(
            {"id": 1, "updated_at": "2024-12-01 00:00:00"}
        )
        with patch.object(service, "_update_record", new_callable=AsyncMock) as upd:
            result = await service._import_table_data(
                db,
                "supported_villages",
                [{"id": 1, "updated_at": "2024-06-01T00:00:00"}],
                "merge",
                1,
            )
        assert result["success"] == 1
        upd.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_import_overwrite(self, service):
        db = MagicMock()
        existing = MagicMock()
        existing.keys.return_value = ["id", "name"]
        db.execute.return_value.fetchone.return_value = existing
        with patch.object(service, "_update_record", new_callable=AsyncMock) as mock_upd:
            result = await service._import_table_data(db, "supported_villages", [{"id": 1, "name": "v2"}], "overwrite", 1)
            assert result["success"] == 1
            assert result["updated"] == 1
            mock_upd.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_import_manual_conflict(self, service):
        db = MagicMock()
        existing = MockRow(id=1, name="v1")
        db.execute.return_value.fetchone.return_value = existing
        result = await service._import_table_data(db, "supported_villages", [{"id": 1, "name": "v2"}], "manual", 1)
        assert result["success"] == 1
        assert len(result["conflicts"]) == 1
        db.add.assert_called_once()

    @pytest.mark.asyncio
    async def test_import_insert_new(self, service):
        db = MagicMock()
        db.execute.return_value.fetchone.return_value = None
        with patch.object(service, "_insert_record", new_callable=AsyncMock) as mock_ins:
            result = await service._import_table_data(db, "supported_villages", [{"id": 99, "name": "new"}], "skip", 1)
            assert result["success"] == 1
            assert result["inserted"] == 1
            mock_ins.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_import_no_id(self, service):
        db = MagicMock()
        with patch.object(service, "_insert_record", new_callable=AsyncMock) as mock_ins:
            result = await service._import_table_data(db, "supported_villages", [{"name": "no_id"}], "skip", 1)
            assert result["success"] == 1
            assert result["inserted"] == 1
            mock_ins.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_import_record_exception(self, service):
        db = MagicMock()
        # 真 SessionTransaction 出异常时不吞异常（MagicMock 默认返回真值会吞），
        # 逐条 SAVEPOINT 的失败路径依赖 `__exit__` 返回假值。
        db.begin_nested.return_value.__exit__.return_value = False
        db.execute.side_effect = Exception("db error")
        result = await service._import_table_data(db, "supported_villages", [{"id": 1}], "skip", 1)
        assert result["failed"] == 1

    # ===================== static methods =====================
    def test_sanitize_column_name_valid(self, service):
        assert service._sanitize_column_name("valid_name") == "valid_name"

    def test_sanitize_column_name_invalid(self, service):
        with pytest.raises(ValueError, match="非法的列名"):
            service._sanitize_column_name("bad-col!")

    def test_validate_table_name_valid(self, service):
        assert service._validate_table_name("users") == "users"

    def test_validate_table_name_invalid_format(self, service):
        with pytest.raises(ValueError, match="非法的表名"):
            service._validate_table_name("bad table name!")

    def test_validate_table_name_not_allowed(self, service):
        with pytest.raises(ValueError, match="表名不在允许列表中"):
            service._validate_table_name("valid_name_but_not_allowed")

    # ===================== _insert_record =====================
    @pytest.mark.asyncio
    async def test_insert_record(self, service):
        db = MagicMock()
        with patch.object(service, "_validate_table_name", return_value="supported_villages"):
            with patch.object(service, "_sanitize_column_name", side_effect=lambda x: x):
                await service._insert_record(db, "supported_villages", {"id": 1, "name": "test"})
                db.execute.assert_called_once()

    @pytest.mark.asyncio
    async def test_insert_record_invalid_column(self, service):
        db = MagicMock()
        with patch.object(service, "_sanitize_column_name", side_effect=ValueError("bad")):
            with pytest.raises(ValueError):
                await service._insert_record(db, "t", {"bad-col!": "val"})

    # ===================== _update_record =====================
    @pytest.mark.asyncio
    async def test_update_record(self, service):
        db = MagicMock()
        with patch.object(service, "_validate_table_name", return_value="supported_villages"):
            with patch.object(service, "_sanitize_column_name", side_effect=lambda x: x):
                await service._update_record(db, "supported_villages", {"id": 1, "name": "updated"})
                db.execute.assert_called_once()

    # ===================== get_conflicts =====================
    @pytest.mark.asyncio
    async def test_get_conflicts(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            from datetime import datetime, timezone
            conflict = MagicMock()
            conflict.id = 1
            conflict.table_name = "t"
            conflict.record_id = "1"
            conflict.conflict_type = "duplicate"
            conflict.local_data = {}
            conflict.import_data = {}
            conflict.created_at = datetime(2024, 1, 1, tzinfo=timezone.utc)
            q = MagicMock()
            f = MagicMock()
            db.query.return_value = q
            q.filter.return_value = f
            f.all.return_value = [conflict]
            result = await service.get_conflicts(1)
            assert len(result) == 1

    @pytest.mark.asyncio
    async def test_get_conflicts_empty(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            q = MagicMock()
            f = MagicMock()
            db.query.return_value = q
            q.filter.return_value = f
            f.all.return_value = []
            result = await service.get_conflicts(1)
            assert result == []

    # ===================== resolve_conflict =====================
    @pytest.mark.asyncio
    async def test_resolve_keep_local(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            c = MagicMock()
            c.resolved = False
            db.query.return_value.filter.return_value.first.return_value = c
            result = await service.resolve_conflict(1, "keep_local")
            assert result["success"] is True
            assert c.resolution == "keep_local"
            db.commit.assert_called_once()

    @pytest.mark.asyncio
    async def test_resolve_use_import(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            c = MagicMock()
            c.table_name = "t"
            c.import_data = {"id": 1}
            c.resolved = False
            db.query.return_value.filter.return_value.first.return_value = c
            with patch.object(service, "_update_record", new_callable=AsyncMock) as m:
                result = await service.resolve_conflict(1, "use_import")
                m.assert_awaited_once()
                assert result["success"] is True

    @pytest.mark.asyncio
    async def test_resolve_merge(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            c = MagicMock()
            c.table_name = "t"
            c.resolved = False
            db.query.return_value.filter.return_value.first.return_value = c
            with patch.object(service, "_update_record", new_callable=AsyncMock):
                result = await service.resolve_conflict(1, "merge", merged_data={"id": 1})
                assert c.merged_data == {"id": 1}

    @pytest.mark.asyncio
    async def test_resolve_merge_no_data(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            c = MagicMock()
            c.resolved = False
            db.query.return_value.filter.return_value.first.return_value = c
            from app.core.error_handler import BusinessLogicError
            with pytest.raises(BusinessLogicError, match="合并数据不能为空"):
                await service.resolve_conflict(1, "merge")

    @pytest.mark.asyncio
    async def test_resolve_not_found(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            db.query.return_value.filter.return_value.first.return_value = None
            from app.core.error_handler import BusinessLogicError
            with pytest.raises(BusinessLogicError, match="冲突记录不存在"):
                await service.resolve_conflict(999, "keep_local")

    # ===================== export_encrypted =====================
    @pytest.mark.asyncio
    async def test_export_encrypted_no_password(self, service):
        from app.core.error_handler import BusinessLogicError
        with pytest.raises(BusinessLogicError, match="密码不能为空"):
            await service.export_encrypted(password=None)

    @pytest.mark.asyncio
    async def test_export_encrypted_short_password(self, service):
        from app.core.error_handler import BusinessLogicError
        with pytest.raises(BusinessLogicError, match="密码长度至少为8位"):
            await service.export_encrypted(password="1234567")

    @pytest.mark.asyncio
    async def test_export_encrypted_full(self, tmp_path, service):
        def _fake_create(data, output_path, password, **kwargs):
            # 真实落一个文件：哈希断言必须基于真实字节，不能靠 mock sha256 自证
            Path(output_path).write_bytes(b"fake-rrs-bytes")

        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data") as me:
                me.return_value = [{"id": 1}]
                with patch(
                    "app.services.data_sync_service.create_encrypted_package",
                    side_effect=_fake_create,
                ):
                    service.sync_dir = tmp_path
                    r = await service.export_encrypted(export_type="full", password="password123")
                    assert r["success"] is True
                    assert r["file_hash"] == hashlib.sha256(b"fake-rrs-bytes").hexdigest()

    @pytest.mark.asyncio
    async def test_export_encrypted_selective(self, tmp_path, service):
        def _fake_create(data, output_path, password, **kwargs):
            Path(output_path).write_bytes(b"selective-bytes")

        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data") as me:
                me.return_value = []
                with patch(
                    "app.services.data_sync_service.create_encrypted_package",
                    side_effect=_fake_create,
                ):
                    service.sync_dir = tmp_path
                    r = await service.export_encrypted(
                        export_type="selective", tables=["supported_villages"], password="password123"
                    )
                    assert r["success"] is True
                    assert r["file_hash"] == hashlib.sha256(b"selective-bytes").hexdigest()

    @pytest.mark.asyncio
    async def test_export_encrypted_skip_unknown(self, tmp_path, service):
        def _fake_create(data, output_path, password, **kwargs):
            Path(output_path).write_bytes(b"skip-bytes")

        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data") as me:
                with patch(
                    "app.services.data_sync_service.create_encrypted_package",
                    side_effect=_fake_create,
                ):
                    service.sync_dir = tmp_path
                    r = await service.export_encrypted(
                        export_type="selective", tables=["unknown"], password="password123"
                    )
                    assert r["success"] is True
                    me.assert_not_called()

    @pytest.mark.asyncio
    async def test_export_encrypted_export_error(self, tmp_path, service):
        def _fake_create(data, output_path, password, **kwargs):
            Path(output_path).write_bytes(b"err-bytes")

        service.sync_dir = tmp_path
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            db = MagicMock()
            mock_get_db.return_value = iter([db])
            with patch.object(service, "_export_table_data") as me:
                me.side_effect = Exception("fail")
                with patch(
                    "app.services.data_sync_service.create_encrypted_package",
                    side_effect=_fake_create,
                ):
                    from app.core.error_handler import BusinessLogicError

                    # 缺表的加密包同样不得以成功返回（收包方会把它当完整数据）
                    with pytest.raises(BusinessLogicError, match="数据导出不完整"):
                        await service.export_encrypted(export_type="full", password="password123")
                    service.logger.error.assert_called()

    @pytest.mark.asyncio
    async def test_export_encrypted_general_exception(self, service):
        with patch("app.services.data_sync_service.get_db") as mock_get_db:
            mock_get_db.side_effect = Exception("big")
            from app.core.error_handler import BusinessLogicError
            with pytest.raises(BusinessLogicError):
                await service.export_encrypted(password="password123")

    # ===================== import_encrypted =====================
    @pytest.mark.asyncio
    async def test_import_encrypted_file_not_exists(self, service):
        from app.core.error_handler import BusinessLogicError
        with pytest.raises(BusinessLogicError, match="数据包文件不存在"):
            await service.import_encrypted("/tmp/nonexistent.rrs", "pwd123")

    @pytest.mark.asyncio
    async def test_import_encrypted_value_error(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.extract_encrypted_package", side_effect=ValueError("bad")):
                from app.core.error_handler import BusinessLogicError
                with pytest.raises(BusinessLogicError, match="bad"):
                    await service.import_encrypted("/tmp/test.rrs", "pwd123")

    @pytest.mark.asyncio
    async def test_import_encrypted_success(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.extract_encrypted_package") as ext:
                ext.return_value = {"metadata": {"package_name": "enc"}, "data": {"supported_villages": [{"id": 1}]}}
                with patch("app.services.data_sync_service.get_db") as mock_get_db:
                    db = MagicMock()
                    mock_get_db.return_value = iter([db])
                    with patch.object(service, "_import_table_data_enhanced", new_callable=AsyncMock) as mi:
                        mi.return_value = {"total": 1, "success": 1, "failed": 0, "inserted": 1, "updated": 0, "skipped": 0, "conflicts": []}
                        r = await service.import_encrypted("/tmp/test.rrs", "pwd123", user_id=1, user_name="admin")
                        assert r["success"] is True

    @pytest.mark.asyncio
    async def test_import_encrypted_skip_unknown(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.extract_encrypted_package") as ext:
                ext.return_value = {"metadata": {}, "data": {"unknown_table": [{"id": 1}]}}
                with patch("app.services.data_sync_service.get_db") as mock_get_db:
                    db = MagicMock()
                    mock_get_db.return_value = iter([db])
                    with patch.object(service, "_import_table_data_enhanced", new_callable=AsyncMock) as mi:
                        r = await service.import_encrypted("/tmp/test.rrs", "pwd123")
                        mi.assert_not_called()
                        assert r["success"] is True

    @pytest.mark.asyncio
    async def test_import_encrypted_table_error(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.extract_encrypted_package") as ext:
                ext.return_value = {"metadata": {}, "data": {"supported_villages": [{"id": 1}]}}
                with patch("app.services.data_sync_service.get_db") as mock_get_db:
                    db = MagicMock()
                    mock_get_db.return_value = iter([db])
                    with patch.object(service, "_import_table_data_enhanced", new_callable=AsyncMock) as mi:
                        mi.side_effect = Exception("err")
                        r = await service.import_encrypted("/tmp/test.rrs", "pwd123")
                        assert len(r["errors"]) == 1
                        assert r["success"] is False

    @pytest.mark.asyncio
    async def test_import_encrypted_general_exception(self, service):
        with patch("pathlib.Path.exists", return_value=True):
            with patch("app.services.data_sync_service.extract_encrypted_package", side_effect=Exception("big")):
                from app.core.error_handler import BusinessLogicError
                with pytest.raises(BusinessLogicError):
                    await service.import_encrypted("/tmp/test.rrs", "pwd123")

    # ===================== _import_table_data_enhanced =====================
    @pytest.mark.asyncio
    async def test_enhanced_skip(self, service):
        db = MagicMock()
        existing = MagicMock()
        existing.keys.return_value = ["id", "name"]
        db.execute.return_value.fetchone.return_value = existing
        r = await service._import_table_data_enhanced(db, "supported_villages", [{"id": 1}], "skip", 1)
        assert r["skipped"] == 1

    @pytest.mark.asyncio
    async def test_enhanced_overwrite(self, service):
        db = MagicMock()
        existing = MagicMock()
        existing.keys.return_value = ["id", "name"]
        db.execute.return_value.fetchone.return_value = existing
        with patch.object(service, "_update_record", new_callable=AsyncMock) as mu:
            r = await service._import_table_data_enhanced(db, "supported_villages", [{"id": 1}], "overwrite", 1)
            assert r["updated"] == 1
            mu.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_enhanced_merge_update(self, service):
        db = MagicMock()
        existing = MagicMock()
        existing.keys.return_value = ["id", "name", "updated_at"]
        existing.__iter__ = MagicMock(return_value=iter([1, "old", "2024-01-01"]))
        db.execute.return_value.fetchone.return_value = existing
        with patch.object(service, "_should_update_record", return_value=True):
            with patch.object(service, "_update_record", new_callable=AsyncMock) as mu:
                r = await service._import_table_data_enhanced(db, "supported_villages", [{"id": 1, "updated_at": "new"}], "merge", 1)
                assert r["updated"] == 1
                mu.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_enhanced_merge_skip(self, service):
        db = MagicMock()
        existing = MagicMock()
        existing.keys.return_value = ["id", "name", "updated_at"]
        existing.__iter__ = MagicMock(return_value=iter([1, "new", "2024-06-01"]))
        db.execute.return_value.fetchone.return_value = existing
        with patch.object(service, "_should_update_record", return_value=False):
            with patch.object(service, "_update_record", new_callable=AsyncMock) as mu:
                r = await service._import_table_data_enhanced(db, "supported_villages", [{"id": 1}], "merge", 1)
                assert r["skipped"] == 1
                mu.assert_not_called()

    @pytest.mark.asyncio
    async def test_enhanced_insert_new(self, service):
        db = MagicMock()
        db.execute.return_value.fetchone.return_value = None
        with patch.object(service, "_insert_record", new_callable=AsyncMock):
            r = await service._import_table_data_enhanced(db, "supported_villages", [{"id": 99}], "merge", 1)
            assert r["inserted"] == 1

    @pytest.mark.asyncio
    async def test_enhanced_no_id(self, service):
        db = MagicMock()
        with patch.object(service, "_insert_record", new_callable=AsyncMock):
            r = await service._import_table_data_enhanced(db, "supported_villages", [{"name": "no_id"}], "merge", 1)
            assert r["inserted"] == 1

    @pytest.mark.asyncio
    async def test_enhanced_exception(self, service):
        db = MagicMock()
        # 逐条 SAVEPOINT 失败路径：替身需与真 SessionTransaction 一致（不吞异常）
        db.begin_nested.return_value.__exit__.return_value = False
        db.execute.side_effect = Exception("db error")
        r = await service._import_table_data_enhanced(db, "supported_villages", [{"id": 1}], "merge", 1)
        assert r["failed"] == 1

    @pytest.mark.asyncio
    async def test_enhanced_empty(self, service):
        db = MagicMock()
        r = await service._import_table_data_enhanced(db, "supported_villages", [], "merge", 1)
        assert r["success"] == 0
        db.commit.assert_called_once()

    # ===================== _should_update_record =====================
    def test_should_update_no_updated_at(self, service):
        assert service._should_update_record({"id": 1}, {"id": 1}) is False

    def test_should_update_missing_in_existing(self, service):
        assert service._should_update_record({"id": 1}, {"id": 1, "updated_at": "2024-01-01"}) is False

    def test_should_update_missing_in_imported(self, service):
        assert service._should_update_record({"id": 1, "updated_at": "2024-01-01"}, {"id": 1}) is False

    def test_should_update_newer_str(self, service):
        from datetime import datetime, timezone
        existing_dt = datetime(2024, 1, 1, tzinfo=timezone.utc)
        result = service._should_update_record(
            {"id": 1, "updated_at": existing_dt},
            {"id": 1, "updated_at": "2024-06-01T00:00:00+00:00"},
        )
        assert result is True

    def test_should_update_older_str(self, service):
        assert service._should_update_record({"id": 1, "updated_at": "2024-06-01"}, {"id": 1, "updated_at": "2024-01-01"}) is False

    def test_should_update_newer_dt(self, service):
        from datetime import datetime, timezone
        r = service._should_update_record(
            {"id": 1, "updated_at": datetime(2024, 1, 1, tzinfo=timezone.utc)},
            {"id": 1, "updated_at": datetime(2024, 6, 1, tzinfo=timezone.utc)},
        )
        assert r is True

    def test_should_update_parse_error(self, service):
        r = service._should_update_record({"id": 1, "updated_at": "bad"}, {"id": 1, "updated_at": "also-bad"})
        assert r is False

    def test_should_update_raw_sqlite_strings(self, service):
        """**生产形态**：两侧都是 raw ``text()`` 查询返回的字符串。

        旧实现直接 ``imported_time > existing_time``（datetime vs str）抛 TypeError，
        被外层 except 吞成 warning 后恒返回 False —— 加密包的"智能合并"永不更新本地
        记录。本用例在旧实现下必失败，用于锁住归一化修复。
        """
        assert service._should_update_record(
            {"id": 1, "updated_at": "2024-01-01 00:00:00"},
            {"id": 1, "updated_at": "2024-06-01T00:00:00"},
        ) is True

    def test_should_update_aware_vs_naive(self, service):
        """aware / naive 混算不得抛 TypeError（naive 按 UTC 解释）。"""
        from datetime import datetime, timezone

        assert service._should_update_record(
            {"id": 1, "updated_at": datetime(2024, 1, 1, tzinfo=timezone.utc)},
            {"id": 1, "updated_at": "2024-06-01 00:00:00"},
        ) is True
        assert service._should_update_record(
            {"id": 1, "updated_at": "2024-06-01 00:00:00"},
            {"id": 1, "updated_at": datetime(2024, 1, 1, tzinfo=timezone.utc)},
        ) is False

    def test_should_update_non_time_types(self, service):
        """非 str/datetime（如 int/None）不得抛异常。"""
        assert service._should_update_record(
            {"id": 1, "updated_at": 123}, {"id": 1, "updated_at": "2024-06-01"}
        ) is False
        assert service._should_update_record(
            {"id": 1, "updated_at": None}, {"id": 1, "updated_at": "2024-06-01"}
        ) is False

    # ===================== module-level instance =====================
    def test_data_sync_service_instance(self):
        with patch("app.utils.paths.get_app_data_dir") as mock_dir:
            mock_dir.return_value = Path("/tmp/test_instance")
            with patch("pathlib.Path.mkdir"):
                from app.services.data_sync_service import data_sync_service
                assert data_sync_service is not None
