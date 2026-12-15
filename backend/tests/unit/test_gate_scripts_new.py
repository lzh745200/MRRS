# -*- coding: utf-8 -*-
"""新增门禁脚本单测：边界坐标系防回归 + 动作守卫覆盖棘轮。"""

import importlib.util
import sys
from pathlib import Path

import pytest
from fastapi import Depends, FastAPI

ROOT = Path(__file__).resolve().parents[3]


def _load(name: str, rel: str):
    spec = importlib.util.spec_from_file_location(name, ROOT / rel)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestBoundaryCrsGate:
    def test_repo_passes(self):
        gate = _load("check_boundary_crs_t", "scripts/check_boundary_crs.py")
        assert gate.check_renderer(gate.RENDERER.read_text(encoding="utf-8")) == []
        assert gate.check_frontend(ROOT) == []

    def test_detects_changed_defaults(self):
        gate = _load("check_boundary_crs_t2", "scripts/check_boundary_crs.py")
        problems = gate.check_renderer('BOUNDARY_CRS = "gcj02"\n')
        assert any("BOUNDARY_CRS" in p for p in problems)
        assert any("--boundary-crs" in p for p in problems)

    def test_detects_wrong_default_value(self):
        gate = _load("check_boundary_crs_t3", "scripts/check_boundary_crs.py")
        text = 'BOUNDARY_CRS = "wgs84"\nparser.add_argument("--boundary-crs", default="gcj02")\n'
        assert any("默认值" in p for p in gate.check_renderer(text))

    def test_detects_frontend_conversion_and_missing_file(self, tmp_path):
        gate = _load("check_boundary_crs_t4", "scripts/check_boundary_crs.py")
        problems = gate.check_frontend(tmp_path)
        assert len(problems) == 2 and all("缺少地图组件" in p for p in problems)

        for rel in gate.FRONTEND_FILES:
            path = tmp_path / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("const x = wgs84ToGcj02(1, 2)\n", encoding="utf-8")
        joined = " ".join(gate.check_frontend(tmp_path))
        assert "wgs84ToGcj02" in joined

    def test_check_pbf_threshold(self, monkeypatch):
        gate = _load("check_boundary_crs_t5", "scripts/check_boundary_crs.py")
        monkeypatch.setattr(gate, "_deviation", lambda *_a: (0.1, 67.0))
        problems, detail = gate.check_pbf("x.pbf", Path("g.json"))
        assert problems == []
        assert detail["offset_m"] == 0.1

        monkeypatch.setattr(gate, "_deviation", lambda *_a: (196.1, 360.0))
        problems, detail = gate.check_pbf("x.pbf", Path("g.json"))
        assert problems and "整体偏移" in problems[0]


class TestActionCoverageGate:
    def _app(self):
        from app.api.v1.deps import require_action

        app = FastAPI()

        @app.get("/api/v1/guarded", dependencies=[Depends(require_action("villages:write", module="villages"))])
        def guarded():
            return {}

        @app.get("/api/v1/plain")
        def plain():
            return {}

        @app.get("/not-api")
        def other():
            return {}

        return app

    def test_scan_and_summarize(self):
        gate = _load("check_action_coverage_t", "scripts/check_action_coverage.py")
        rows = gate.scan_routes(self._app())
        assert len(rows) == 2
        assert gate.summarize(rows) == {
            "total_routes": 2, "guarded_routes": 1, "unguarded_routes": 1, "ratio": 0.5,
        }
        assert gate.unknown_permission_problems(rows) == []

    def test_unknown_permission_detected(self):
        gate = _load("check_action_coverage_t2", "scripts/check_action_coverage.py")
        rows = [{"path": "/api/v1/x", "permissions": ["nope:write"], "modules": ["nope"]}]
        problems = gate.unknown_permission_problems(rows)
        assert problems and "未知动作权限码" in problems[0]

    def test_compare_ratchets(self):
        gate = _load("check_action_coverage_t3", "scripts/check_action_coverage.py")
        base = {"total_routes": 10, "guarded_routes": 3, "unguarded_routes": 7}
        assert gate.compare({"total_routes": 10, "guarded_routes": 3, "unguarded_routes": 7}, base) == []
        dropped = gate.compare({"total_routes": 10, "guarded_routes": 2, "unguarded_routes": 8}, base)
        assert any("已挂守卫路由数下降" in p for p in dropped)
        assert any("未覆盖路由数上升" in p for p in dropped)
        # 旧基线只记录 total/guarded 时也能推导 unguarded
        assert gate.compare({"total_routes": 9, "guarded_routes": 3, "unguarded_routes": 6},
                            {"total_routes": 10, "guarded_routes": 3}) == []
