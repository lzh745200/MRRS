# -*- coding: utf-8 -*-
"""v1.19.14 守卫可观测与判定入口（评审 #12/#13/#14）单测。

覆盖：guard_metrics（结构化记录/计数/快照/上限）、write_route_map 的
路由模板判定（别名覆盖 / 只读 POST 分类）、grant_guard 的影子记录与放行记录、
perm_modes 紧急回退开关、/system/metrics/guards 端点。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.core import grant_guard as gg
from app.core import guard_metrics as gm
from app.core import perm_modes as pm
from app.core import write_route_map as wrm


def _req(method="POST", path="/api/v1/projects", auth=None, route=None):
    headers = {} if auth is None else {"authorization": auth}
    scope = {"route": route} if route is not None else None
    req = SimpleNamespace(
        method=method, url=SimpleNamespace(path=path), headers=headers
    )
    if scope is not None:
        req.scope = scope
    return req


@pytest.fixture(autouse=True)
def _clean_metrics():
    gm.reset()
    yield
    gm.reset()


# ── perm_modes 紧急回退开关 ────────────────────────────────────────────────


class TestEmergency:
    def test_default_false(self, monkeypatch):
        monkeypatch.setattr("app.core.config.settings", SimpleNamespace())
        assert pm.emergency_disabled() is False

    def test_emergency_forces_all_modes_off(self, monkeypatch):
        monkeypatch.setattr(
            "app.core.config.settings",
            SimpleNamespace(
                GUARD_EMERGENCY_DISABLED=True,
                GRANT_GUARD_MODE="enforce",
                ACTION_GUARD_MODE="enforce",
                READ_GUARD_MODE="enforce",
            ),
        )
        assert pm.emergency_disabled() is True
        assert pm.grant_mode() == "off"
        assert pm.action_mode() == "off"
        assert pm.read_mode() == "off"


# ── guard_metrics ──────────────────────────────────────────────────────────


class TestGuardMetrics:
    def test_snapshot_empty(self):
        snap = gm.snapshot()
        assert set(snap) == {"write", "action", "read"}
        assert snap["write"] == {
            "decisions": 0,
            "would_block": 0,
            "blocked": 0,
            "by_route": {},
            "by_module": {},
            "recent": [],
        }

    def test_record_snapshot_and_log_fields(self, caplog):
        user = SimpleNamespace(id=7, username="alice", role="user", organization_id=3)
        with caplog.at_level(logging.WARNING):
            entry = gm.record_decision(
                "write",
                "shadow",
                would_block=True,
                blocked=False,
                module="projects",
                method="post",
                route="/api/v1/projects/{project_id}",
                path="/api/v1/projects/12",
                user=user,
                reason="level=view",
            )
        assert entry["user_id"] == 7
        assert entry["username"] == "alice"
        assert entry["role"] == "user"
        assert entry["organization_id"] == 3
        assert entry["method"] == "POST"
        assert entry["would_block"] is True and entry["blocked"] is False
        snap = gm.snapshot()["write"]
        assert snap["decisions"] == 1 and snap["would_block"] == 1 and snap["blocked"] == 0
        assert snap["by_route"]["/api/v1/projects/{project_id}"] == {
            "decisions": 1,
            "would_block": 1,
        }
        assert snap["by_module"]["projects"]["would_block"] == 1
        assert len(snap["recent"]) == 1
        # 日志白名单：只含结构化字段，不带请求正文/凭据
        logged = [r.getMessage() for r in caplog.records if "guard_decision" in r.getMessage()]
        assert logged and "password" not in logged[0] and "token" not in logged[0]

    def test_record_without_user_and_route_fallback(self):
        gm.record_decision(
            "write",
            "enforce",
            would_block=False,
            blocked=False,
            module=None,
            method="POST",
            route="",
            path="/x",
            user=None,
        )
        snap = gm.snapshot()["write"]
        assert snap["decisions"] == 1
        # 无路由模板 → 以方法名作桶键，模块缺省 "-"
        assert snap["by_route"]["POST"]["decisions"] == 1
        assert snap["by_module"]["-"]["would_block"] == 0
        assert snap["recent"][0]["user_id"] is None

    def test_route_and_module_bucket_overflow_and_reset(self, monkeypatch):
        monkeypatch.setattr(gm, "_MAX_ROUTE_KEYS", 2)
        for idx in range(4):
            gm.record_decision(
                "write", "shadow", would_block=False, blocked=False,
                module=f"m{idx}", method="POST", route=f"/r{idx}", path=f"/r{idx}",
            )
        snap = gm.snapshot()["write"]
        assert set(snap["by_route"]) == {"/r0", "/r1", "__other__"}
        assert snap["by_route"]["__other__"]["decisions"] == 2
        # 模块分布键数超过上限同样归入 __other__
        assert "__other__" in snap["by_module"]
        gm.reset()
        assert gm.snapshot()["write"]["decisions"] == 0


# ── write_route_map 新判定入口 ────────────────────────────────────────────


class TestRouteTemplateResolution:
    def test_scope_route_template_paths(self):
        assert wrm._scope_route_template(_req()) is None
        assert wrm._scope_route_template(_req(route=SimpleNamespace(path="///"))) is not None
        assert wrm._scope_route_template(_req(route=SimpleNamespace(path=None))) is None
        assert wrm._scope_route_template(SimpleNamespace()) is None

    def test_is_read_only_post(self):
        assert wrm.is_read_only_post(_req(method="GET", path="/api/v1/data-packages/preview")) is False
        # 无路由对象时按模板正则匹配
        assert wrm.is_read_only_post(_req(path="/api/v1/data-packages/preview")) is True
        assert wrm.is_read_only_post(
            _req(path="/api/v1/system/spaces/restore/precheck")
        ) is True
        assert wrm.is_read_only_post(_req(path="/api/v1/projects")) is False
        # 有路由对象时按模板精确判定
        route = SimpleNamespace(path="/api/v1/data-packages/preview")
        assert wrm.is_read_only_post(_req(path="/x", route=route)) is True
        route2 = SimpleNamespace(path="/api/v1/data-packages")
        assert wrm.is_read_only_post(_req(path="/api/v1/data-packages/preview", route=route2)) is False

    def test_read_only_set_excludes_mutating_posts(self):
        for template in (
            "/api/v1/auth/login",
            "/api/v1/two-factor/verify",
            "/api/v1/machine-code/verify-machine-code",
            "/api/v1/export",
        ):
            assert template not in wrm.READ_ONLY_POST_ROUTES

    def test_resolve_module_for_request_template_and_override(self, monkeypatch):
        route = SimpleNamespace(path="/api/v1/funds/{fund_id}/approve")
        assert wrm.resolve_module_for_request(_req(route=route)) == "funds"
        # 别名覆盖优先于前缀规则
        monkeypatch.setitem(wrm.ROUTE_MODULE_OVERRIDES, "/api/v1/funds/{fund_id}/approve", "custom-alias")
        assert wrm.resolve_module_for_request(_req(route=route)) == "custom-alias"
        # 无路由对象：精确路径覆盖
        monkeypatch.setitem(wrm.ROUTE_MODULE_OVERRIDES, "/api/v1/legacy-alias", "system")
        assert wrm.resolve_module_for_request(_req(path="/api/v1/legacy-alias/")) == "system"
        # 无路由对象：回退前缀规则
        assert wrm.resolve_module_for_request(_req(path="/api/v1/projects/1")) == "projects"
        assert wrm.resolve_module_for_request(_req(path="/api/v1/nope")) is None

    def test_template_regex_with_params(self):
        rx = wrm._template_to_regex("/api/v1/x/{item_id}/y")
        assert rx.match("/api/v1/x/42/y") is not None
        assert rx.match("/api/v1/x/42/z") is None


# ── grant_guard 影子记录 ──────────────────────────────────────────────────


class TestGuardRecording:
    async def test_shadow_read_only_post_short_circuits(self, monkeypatch):
        monkeypatch.setattr(gg, "current_mode", lambda: gg.MODE_SHADOW)
        await gg.enforce_write_grant(_req(path="/api/v1/data-packages/preview"))
        assert gm.snapshot()["write"]["decisions"] == 0

    async def test_shadow_deny_records_would_block(self, monkeypatch):
        from app.services.effective_grant_service import GrantMatrix

        monkeypatch.setattr(gg, "current_mode", lambda: gg.MODE_SHADOW)
        monkeypatch.setattr(gg, "resolve_user", lambda _r, _d: SimpleNamespace(
            id=1, username="u1", role="user", organization_id=2))
        monkeypatch.setattr(
            "app.services.effective_grant_service.get_grant_matrix",
            lambda _db, _u: GrantMatrix(active=True, levels={"projects": "view"}),
        )
        await gg.enforce_write_grant(_req(path="/api/v1/projects/1"))
        snap = gm.snapshot()["write"]
        assert snap["would_block"] == 1 and snap["blocked"] == 0
        recent = snap["recent"][0]
        assert recent["username"] == "u1" and recent["role"] == "user"
        assert recent["organization_id"] == 2
        assert recent["module"] == "projects"
        assert recent["would_block"] is True

    async def test_enforce_deny_records_blocked(self, monkeypatch):
        from app.services.effective_grant_service import GrantMatrix

        monkeypatch.setattr(gg, "current_mode", lambda: gg.MODE_ENFORCE)
        monkeypatch.setattr(gg, "resolve_user", lambda _r, _d: "USER")
        monkeypatch.setattr(
            "app.services.effective_grant_service.get_grant_matrix",
            lambda _db, _u: GrantMatrix(active=True, levels={"projects": "none"}),
        )
        with pytest.raises(HTTPException):
            await gg.enforce_write_grant(_req(path="/api/v1/projects/1"))
        snap = gm.snapshot()["write"]
        assert snap["blocked"] == 1 and snap["would_block"] == 1

    async def test_allowed_decision_recorded(self, monkeypatch):
        from app.services.effective_grant_service import GrantMatrix

        monkeypatch.setattr(gg, "current_mode", lambda: gg.MODE_SHADOW)
        monkeypatch.setattr(gg, "resolve_user", lambda _r, _d: "USER")
        monkeypatch.setattr(
            "app.services.effective_grant_service.get_grant_matrix",
            lambda _db, _u: GrantMatrix(active=True, levels={"projects": "edit"}),
        )
        await gg.enforce_write_grant(_req(path="/api/v1/projects/1"))
        snap = gm.snapshot()["write"]
        assert snap["decisions"] == 1 and snap["blocked"] == 0 and snap["would_block"] == 0
        assert snap["recent"][0]["module"] == "projects"

    def test_route_template_helper(self):
        route = SimpleNamespace(path="/api/v1/projects/{project_id}")
        assert gg._route_template(_req(route=route), "/api/v1/projects/1") == "/api/v1/projects/{project_id}"
        assert gg._route_template(_req(), "/api/v1/projects/1") == "/api/v1/projects/1"
        # 路由对象存在但模板为空/非字符串 → 退回具体路径
        assert gg._route_template(_req(route=SimpleNamespace(path="")), "/x") == "/x"
        assert gg._route_template(_req(route=SimpleNamespace(path=None)), "/x") == "/x"
        assert gm._route_template(_req(route=SimpleNamespace(path="")), "/x") == "/x"
        assert gm._route_template(_req(route=SimpleNamespace(path=None)), "/x") == "/x"
        assert gm._route_template(_req(), "/x") == "/x"


# ── /system/metrics/guards ─────────────────────────────────────────────────


class TestGuardMetricsEndpoint:
    async def test_admin_reads_guards_and_modes(self, monkeypatch):
        from app.api.v1.system import metrics as metrics_api

        monkeypatch.setattr(
            "app.core.config.settings",
            SimpleNamespace(
                GRANT_GUARD_MODE="shadow", ACTION_GUARD_MODE="shadow",
                READ_GUARD_MODE="off", GUARD_EMERGENCY_DISABLED=False,
                METRICS_ENABLED=True,
            ),
        )
        gm.record_decision(
            "write", "shadow", would_block=True, blocked=False,
            module="projects", method="POST", route="/api/v1/projects", path="/api/v1/projects",
        )
        admin = SimpleNamespace(id=1, username="root", role="super_admin", is_superuser=True)
        result = await metrics_api.get_guard_metrics(current_user=admin)
        data = result["data"]
        assert data["guards"]["write"]["would_block"] == 1
        assert data["modes"]["grant"] == "shadow"
        assert data["modes"]["emergency_disabled"] is False
        assert set(data["auth_status"]) == {"401", "403"}

    async def test_non_admin_denied(self):
        from app.api.v1.system import metrics as metrics_api

        with pytest.raises(HTTPException) as exc:
            await metrics_api.get_guard_metrics(
                current_user=SimpleNamespace(id=2, role="user", is_superuser=False)
            )
        assert exc.value.status_code == 403


# ── 读守卫：模板解析与统一指标（评审 #12/#13/#14 补齐） ───────────────────


class TestReadGuardObservability:
    def _patch(self, monkeypatch, mode="shadow"):
        monkeypatch.setattr(
            "app.core.config.settings",
            SimpleNamespace(
                READ_GUARD_MODE=mode, PERM_ENFORCE_MODULES="",
                GUARD_EMERGENCY_DISABLED=False,
            ),
        )

    async def test_read_guard_uses_route_template_and_records_allow(self, monkeypatch):
        from app.services.effective_grant_service import GrantMatrix

        self._patch(monkeypatch, "shadow")
        user = SimpleNamespace(id=5, username="u5", role="user", organization_id=2)
        monkeypatch.setattr(gg, "resolve_user", lambda _r, _d: user)
        monkeypatch.setattr(
            "app.services.effective_grant_service.get_grant_matrix",
            lambda _db, _u: GrantMatrix(active=True, levels={"projects": "view"}),
        )
        # 模板归 projects（view 可见），原始路径前缀是 funds（矩阵无该键 → none）
        # 若仍按路径前缀判定会被误拦；按模板判定应放行且记录 read allow。
        request = _req(
            method="GET", path="/api/v1/funds/1",
            route=SimpleNamespace(path="/api/v1/projects/{project_id}"),
        )
        await gg.enforce_read_grant(request)
        snap = gm.snapshot()["read"]
        assert snap["decisions"] == 1 and snap["would_block"] == 0
        assert snap["recent"][0]["module"] == "projects"
        assert snap["recent"][0]["route"] == "/api/v1/projects/{project_id}"

    async def test_read_guard_deny_records_would_block_and_blocks_in_enforce(self, monkeypatch):
        from fastapi import HTTPException
        from app.services.effective_grant_service import GrantMatrix

        self._patch(monkeypatch, "enforce")
        user = SimpleNamespace(id=6, username="u6", role="user", organization_id=2)
        monkeypatch.setattr(gg, "resolve_user", lambda _r, _d: user)
        monkeypatch.setattr(
            "app.services.effective_grant_service.get_grant_matrix",
            lambda _db, _u: GrantMatrix(active=True, levels={"projects": "none"}),
        )
        request = _req(
            method="GET", path="/api/v1/projects/1",
            route=SimpleNamespace(path="/api/v1/projects/{project_id}"),
        )
        with pytest.raises(HTTPException) as exc:
            await gg.enforce_read_grant(request)
        assert exc.value.status_code == 403
        snap = gm.snapshot()["read"]
        assert snap["would_block"] == 1 and snap["blocked"] == 1
        assert snap["by_module"]["projects"]["would_block"] == 1

    async def test_read_guard_unmapped_counts_without_would_block(self, monkeypatch):
        self._patch(monkeypatch, "shadow")
        request = _req(method="GET", path="/api/v1/nope")
        await gg.enforce_read_grant(request)
        snap = gm.snapshot()["read"]
        assert snap["decisions"] == 1 and snap["would_block"] == 0
        assert snap["recent"][0]["reason"] == "unmapped"


def test_read_only_post_route_classification_covers_query_endpoints():
    """评审 #14：查询/预检类 POST 显式分类（含报表筛选/钻取、分析对比、AI 计算、对比图）。"""
    for path in (
        "/api/v1/reports/analytics/filter",
        "/api/v1/reports/analytics/drill-down",
        "/api/v1/analytics/comparison",
        "/api/v1/analytics/generate-report",
        "/api/v1/media/photos/compare-image",
        "/api/v1/ai/analyze",
        "/api/v1/ai/recommendations",
        "/api/v1/ai-enhanced/predict",
        "/api/v1/ai-enhanced/recommendations/fund-allocation",
        "/api/v1/system-health/integrity-check",
    ):
        assert path in wrm.READ_ONLY_POST_ROUTES
        assert wrm.is_read_only_post(_req(path=path)) is True
    # 写入类 POST 不得被误分类
    for path in (
        "/api/v1/effectiveness/evaluate",
        "/api/v1/data-quality/clean",
        "/api/v1/org-grants/1/export",
    ):
        assert path not in wrm.READ_ONLY_POST_ROUTES
