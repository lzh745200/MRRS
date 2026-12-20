"""app.api.v1.rural_works 覆盖率攻坚测试

覆盖点：
- _parse_query_date：空值/各格式解析/非法回退 None
- 全部 10 个端点：service 委托 + NotFound 分支
- batch_delete：空 ids、工作日志异常降级
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

import app.api.v1.rural_works as rw
from app.core.exceptions import NotFoundException


def _user():
    return SimpleNamespace(id=1, username="admin", role="admin")


@pytest.fixture
def svc():
    with patch.object(rw, "RuralWorkService") as m:
        yield m.return_value


class TestParseQueryDate:
    def test_empty_returns_none(self):
        assert rw._parse_query_date(None) is None
        assert rw._parse_query_date("   ") is None

    def test_valid_formats(self):
        assert rw._parse_query_date("2026-01-01") is not None
        assert rw._parse_query_date("2026-01-01T10:30") is not None
        assert rw._parse_query_date("2026-01-01T10:30:00") is not None
        assert rw._parse_query_date("2026-01-01 10:30:00") is not None

    def test_invalid_returns_none(self):
        assert rw._parse_query_date("not-a-date") is None


class TestEndpoints:
    async def test_list(self, svc):
        svc.get_rural_works.return_value = ([{"id": 1}], 1)
        result = await rw.list_rural_works(
            skip=0, limit=10, status="done", type="t", village_id=1,
            search="k", start_date="2026-01-01", end_date="bad", year=2026,
            order_by="created_at", order_desc=True, db=MagicMock(), current_user=_user(),
        )
        assert result["data"]["total"] == 1
        # 端点必须把原始 ISO 字符串交给服务层（服务内部用 datetime.fromisoformat 解析；
        # 若端点先转成 datetime 再传，会抛 TypeError 使列表接口 500）
        kwargs = svc.get_rural_works.call_args.kwargs
        assert kwargs["start_date"] == "2026-01-01"
        assert kwargs["end_date"] == "bad"

    async def test_statistics(self, svc):
        svc.get_statistics.return_value = SimpleNamespace(model_dump=lambda: {"a": 1})
        result = await rw.get_statistics(MagicMock(), _user())
        assert result.data == {"a": 1}

    async def test_villages(self, svc):
        svc.get_villages_for_select.return_value = [{"id": 1}]
        result = await rw.get_villages_for_select(MagicMock(), _user())
        assert result.data == [{"id": 1}]

    async def test_report(self, svc):
        svc.generate_work_report.return_value = {"summary": 1}
        result = await rw.generate_work_report(2026, "2026-01-01", None, MagicMock(), _user())
        assert result.data == {"summary": 1}

    async def test_years(self, svc):
        svc.get_available_years.return_value = [2026]
        result = await rw.get_available_years(MagicMock(), _user())
        assert result.data == [2026]

    async def test_get_found(self, svc):
        svc.get_rural_work_by_id.return_value = {"id": 1}
        result = await rw.get_rural_work(1, MagicMock(), _user())
        assert result.data == {"id": 1}

    async def test_get_not_found(self, svc):
        svc.get_rural_work_by_id.return_value = None
        with pytest.raises(NotFoundException):
            await rw.get_rural_work(99, MagicMock(), _user())

    async def test_create(self, svc):
        svc.create_rural_work.return_value = {"id": 1}
        result = await rw.create_rural_work(SimpleNamespace(), MagicMock(), _user())
        assert result.message == "创建成功"

    async def test_update_found(self, svc):
        svc.update_rural_work.return_value = {"id": 1}
        result = await rw.update_rural_work(1, SimpleNamespace(), MagicMock(), _user())
        assert result.message == "更新成功"

    async def test_update_not_found(self, svc):
        svc.update_rural_work.return_value = None
        with pytest.raises(NotFoundException):
            await rw.update_rural_work(99, SimpleNamespace(), MagicMock(), _user())

    async def test_delete_found(self, svc):
        svc.delete_rural_work.return_value = True
        result = await rw.delete_rural_work(1, MagicMock(), _user())
        assert result.message == "删除成功"

    async def test_delete_not_found(self, svc):
        svc.delete_rural_work.return_value = False
        with pytest.raises(NotFoundException):
            await rw.delete_rural_work(99, MagicMock(), _user())

    async def test_batch_delete_with_worklog(self, svc):
        svc.batch_delete.return_value = 2
        with patch("app.services.work_log_service.write_work_log") as m_log:
            result = await rw.batch_delete_rural_works({"ids": [1, 2]}, MagicMock(), _user())
        # W27 真门禁：管理员直通，不再产生「已通过但无事可做」的伪审批任务
        assert result.data["deleted"] == 2
        assert "approval_task_id" not in result.data
        m_log.assert_called_once()

    async def test_batch_delete_worklog_exception_degrades(self, svc):
        svc.batch_delete.return_value = 1
        with patch("app.services.work_log_service.write_work_log", side_effect=RuntimeError("boom")):
            result = await rw.batch_delete_rural_works({"ids": [1]}, MagicMock(), _user())
        assert result.data["deleted"] == 1

    async def test_batch_delete_non_dict_payload(self, svc):
        result = await rw.batch_delete_rural_works([], MagicMock(), _user())
        assert result.data == {"deleted": 0}


def _normal_user():
    return SimpleNamespace(id=2, username="u", role="user", is_superuser=False)


class TestRuralWorkApprovalGate:
    """W27 真门禁：非管理员变更不落库，只登记待审批任务。"""

    async def test_update_gated_for_normal_user(self, svc):
        svc.get_rural_work_by_id.return_value = {"id": 3, "name": "旧工作"}
        data = SimpleNamespace(model_dump=lambda **kw: {"name": "新工作"})
        with patch.object(rw, "open_change_approval", return_value=42) as gate:
            result = await rw.update_rural_work(3, data, MagicMock(), _normal_user())
        assert result.data["pending_approval"] is True
        assert result.data["approval_task_id"] == 42
        svc.update_rural_work.assert_not_called()
        assert gate.call_args.kwargs["change_data"] == {"name": "新工作"}

    async def test_update_change_data_isoformat_dates(self, svc):
        from datetime import datetime

        svc.get_rural_work_by_id.return_value = {"id": 3, "name": "旧工作"}
        data = SimpleNamespace(
            model_dump=lambda **kw: {
                "start_date": datetime(2026, 1, 2, 3, 4, 5),
                "end_date": datetime(2026, 2, 3),
                "name": "新工作",
            }
        )
        with patch.object(rw, "open_change_approval", return_value=7) as gate:
            await rw.update_rural_work(3, data, MagicMock(), _normal_user())
        assert gate.call_args.kwargs["change_data"]["start_date"] == "2026-01-02T03:04:05"
        assert gate.call_args.kwargs["change_data"]["end_date"] == "2026-02-03T00:00:00"

    async def test_update_gate_accepts_plain_dict(self):
        assert rw._approval_change_data({"name": "x"}) == {"name": "x"}
        assert rw._approval_change_data(None) == {}

    async def test_update_not_found_before_gate(self, svc):
        svc.get_rural_work_by_id.return_value = None
        with pytest.raises(NotFoundException):
            await rw.update_rural_work(99, SimpleNamespace(), MagicMock(), _normal_user())

    async def test_delete_gated_for_normal_user(self, svc):
        svc.get_rural_work_by_id.return_value = {"id": 3, "name": "旧工作"}
        with patch.object(rw, "open_change_approval", return_value=43) as gate:
            result = await rw.delete_rural_work(3, MagicMock(), _normal_user())
        assert result.data["pending_approval"] is True
        assert result.data["approval_task_id"] == 43
        svc.delete_rural_work.assert_not_called()
        assert gate.call_args.kwargs["change_data"] == {rw.DELETED_KEY: True, "name": "旧工作"}

    async def test_delete_not_found_before_gate(self, svc):
        svc.get_rural_work_by_id.return_value = None
        with pytest.raises(NotFoundException):
            await rw.delete_rural_work(99, MagicMock(), _normal_user())

    async def test_batch_delete_gated_for_normal_user(self, svc):
        with patch.object(rw, "open_change_approval", return_value=44) as gate:
            result = await rw.batch_delete_rural_works({"ids": [1, 2]}, MagicMock(), _normal_user())
        assert result.data["approval_task_id"] == 44
        assert result.data["pending_approval"] is True
        assert result.data["deleted"] == 0
        svc.batch_delete.assert_not_called()
        assert gate.call_args.kwargs["change_data"]["ids"] == [1, 2]
        assert gate.call_args.kwargs["entity_id"] == 0


class TestApplyRuralWorkApprovalResult:
    """审批终态回写：真正应用字段/删除（W27 真门禁）。"""

    @staticmethod
    def _task(status="approved", change_data=None, entity_id=5):
        return SimpleNamespace(
            status=status, change_data=change_data, entity_id=entity_id, id=9
        )

    def test_rejected_is_noop(self):
        db = MagicMock()
        rw._apply_rural_work_approval_result(
            db, self._task(status="rejected", change_data={"name": "x"})
        )
        db.query.assert_not_called()

    def test_update_applies_fields_and_parses_dates(self):
        from datetime import datetime

        work = SimpleNamespace(name="old", start_date=None, end_date=None)
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = work
        rw._apply_rural_work_approval_result(
            db,
            self._task(change_data={
                "name": "new",
                "start_date": "2026-01-02T03:04:05",
                "end_date": "not-a-date",
                "ghost_field": 1,
            }),
        )
        assert work.name == "new"
        assert work.start_date == datetime(2026, 1, 2, 3, 4, 5)
        assert work.end_date is None
        db.flush.assert_called_once()

    def test_update_empty_change_data_flushes(self):
        work = SimpleNamespace(name="old")
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = work
        rw._apply_rural_work_approval_result(db, self._task(change_data={}))
        assert work.name == "old"
        db.flush.assert_called_once()

    def test_update_missing_entity_id(self):
        db = MagicMock()
        rw._apply_rural_work_approval_result(
            db, self._task(change_data={"name": "x"}, entity_id=None)
        )
        db.query.assert_not_called()

    def test_update_record_missing(self):
        db = MagicMock()
        db.query.return_value.filter.return_value.first.return_value = None
        rw._apply_rural_work_approval_result(db, self._task(change_data={"name": "x"}))
        db.flush.assert_not_called()

    def test_delete_single(self):
        db = MagicMock()
        rw._apply_rural_work_approval_result(
            db, self._task(change_data={rw.DELETED_KEY: True}, entity_id=5)
        )
        db.query.return_value.filter.return_value.delete.assert_called_once_with(
            synchronize_session=False
        )
        db.flush.assert_called_once()

    def test_delete_batch_filters_invalid_ids(self):
        db = MagicMock()
        rw._apply_rural_work_approval_result(
            db,
            self._task(change_data={rw.DELETED_KEY: True, "ids": [1, "bad", None]}),
        )
        db.query.return_value.filter.return_value.delete.assert_called_once_with(
            synchronize_session=False
        )

    def test_delete_without_ids_warns(self):
        db = MagicMock()
        rw._apply_rural_work_approval_result(
            db, self._task(change_data={rw.DELETED_KEY: True}, entity_id=None)
        )
        db.query.assert_not_called()
