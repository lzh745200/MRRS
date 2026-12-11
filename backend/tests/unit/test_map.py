"""Tests for map.py — map visualization API."""
import json
from unittest.mock import MagicMock, patch
import pytest

BASE = "/api/v1/map"


# ── Internal function tests ──────────────────────────────────────────

class TestGetCoords:
    def test_returns_exact_when_provided(self):
        from app.api.v1.map import _get_coords
        result = _get_coords(26.5, 107.5, "都匀市", 1, "test")
        assert result == (107.5, 26.5, False)

    def test_estimated_with_county_match(self):
        from app.api.v1.map import _get_coords
        result = _get_coords(None, None, "都匀市", 1, "test")
        lng, lat, estimated = result
        assert estimated is True
        assert 107.51 < lng < 107.53
        assert 26.25 < lat < 26.27

    def test_estimated_partial_match(self):
        from app.api.v1.map import _get_coords
        result = _get_coords(None, None, "都匀", 1, "test")
        lng, lat, estimated = result
        assert estimated is True

    def test_estimated_no_match_fallback(self):
        from app.api.v1.map import _get_coords
        result = _get_coords(None, None, "未知县", 1, "test")
        lng, lat, estimated = result
        assert estimated is True
        assert 107.45 < lng < 107.55
        assert 26.25 < lat < 26.35

    def test_deterministic_same_seed(self):
        from app.api.v1.map import _get_coords
        r1 = _get_coords(None, None, "荔波县", 42, "相同名称")
        r2 = _get_coords(None, None, "荔波县", 42, "相同名称")
        assert r1 == r2

    def test_deterministic_different_seed(self):
        from app.api.v1.map import _get_coords
        r1 = _get_coords(None, None, "荔波县", 1, "a")
        r2 = _get_coords(None, None, "荔波县", 2, "b")
        assert r1 != r2  # different seed → different offset

    def test_exact_lat_only(self):
        from app.api.v1.map import _get_coords
        result = _get_coords(26.5, None, "福泉市", 1, "test")
        lng, lat, estimated = result
        assert estimated is True
        # lat=None means fallback to 福泉市 center (26.6868) ± 0.008 offset
        assert 26.678 < lat < 26.695
        assert 107.505 < lng < 107.522


class TestCountyCoordsLookup:
    """全省 88 县 + 9 市州兜底坐标（2026-12-11 新增）"""

    def test_name_variants(self):
        from app.api.v1.map import _name_variants
        v = _name_variants("三都水族自治县")
        assert "三都水族自治县" in v
        assert "三都水族县" in v  # 自治县→县
        assert _name_variants("") == set()
        assert _name_variants(None) == set()
        # 整个名称都是后缀时，去后缀结果为空，不应加入空键
        assert _name_variants("县") == {"县"}

    def test_lookup_exact_and_prefix(self):
        from app.api.v1.map import _lookup_place
        assert _lookup_place("南明区") is not None
        # 市州全称前缀
        assert _lookup_place("黔南布依族苗族自治州都匀市") is not None
        # 简称前缀走"包含匹配"兜底
        assert _lookup_place("黔南州都匀市") is not None
        # 省份前缀
        assert _lookup_place("贵州省都匀市") is not None

    def test_lookup_none_and_unknown(self):
        from app.api.v1.map import _lookup_place
        assert _lookup_place(None) is None
        assert _lookup_place("") is None
        assert _lookup_place("火星县") is None
        # 市州前缀能剥离但剩余部分仍未知：跳过该前缀继续匹配，
        # 最终由"包含匹配"落到市州中心（不是 None）
        assert _lookup_place("黔南布依族苗族自治州火星县") is not None

    def test_load_missing_file_falls_back(self, monkeypatch, tmp_path):
        import app.api.v1.map as map_mod
        monkeypatch.setattr(map_mod, "_COUNTY_LOOKUP", None)
        monkeypatch.setattr(map_mod, "_COUNTY_RAW", None)
        monkeypatch.setattr(map_mod, "_COUNTY_COORDS_PATH", tmp_path / "missing.json")
        lookup = map_mod._load_county_coords()
        assert "都匀市" in lookup  # 内置黔南字典仍可用
        assert "南明区" not in lookup

    def test_coords_usable(self):
        from app.api.v1.map import _coords_usable
        assert _coords_usable(26.5, 107.5) is True
        assert _coords_usable("26.5", "107.5") is True
        assert _coords_usable("abc", 107.5) is False
        assert _coords_usable(float("nan"), 107.5) is False
        assert _coords_usable(100.0, 107.5) is False  # 纬度越界
        assert _coords_usable(26.5, 0.0) is False  # 落在贵州外接矩形外

    def test_non_qiannan_county_estimated_in_own_county(self):
        """非黔南县的無坐标村必须落在本县，而不是被丢到黔南中心"""
        from app.api.v1.map import _get_coords
        lng, lat, estimated = _get_coords(None, None, "南明区", 1, "测试村")
        assert estimated is True
        assert 106.6 < lng < 106.95 and 26.4 < lat < 26.7
        lng2, lat2, _ = _get_coords(None, None, "兴义市", 1, "测试村")
        assert 104.7 < lng2 < 105.1 and 24.8 < lat2 < 25.2

    def test_prefecture_name_estimated(self):
        from app.api.v1.map import _get_coords
        lng, lat, estimated = _get_coords(None, None, "贵阳市", 1, "测试村")
        assert estimated is True
        assert 106.4 < lng < 107.0 and 26.4 < lat < 27.0

    def test_invalid_stored_coords_fall_back_to_estimate(self):
        """脏坐标（0,0 / 越界）不能直接返回，否则标记画在地图外等于消失"""
        from app.api.v1.map import _get_coords
        lng, lat, estimated = _get_coords(0.0, 0.0, "南明区", 1, "测试村")
        assert estimated is True
        assert 106.6 < lng < 106.95 and 26.4 < lat < 26.7


class TestTownshipCoords:
    """乡镇级坐标兜底（2026-12-11 新增：解决同县村庄全挤在县中心的问题）"""

    def test_township_base(self):
        from app.api.v1.map import _township_base
        assert _township_base("平浪镇") == "平浪"
        assert _township_base("归兰水族乡") == "归兰"
        assert _township_base("无后缀") == "无后缀"
        assert _township_base("") == ""

    def test_lookup_township_known(self):
        from app.api.v1.map import _lookup_township
        hit = _lookup_township("平浪镇")
        assert hit is not None
        lng, lat = hit
        assert 107.3 < lng < 107.5 and 26.0 < lat < 26.2

    def test_lookup_township_unknown(self):
        from app.api.v1.map import _lookup_township
        assert _lookup_township(None) is None
        assert _lookup_township("") is None
        assert _lookup_township("火星镇") is None

    def test_lookup_township_disambiguation(self, monkeypatch):
        """同名乡镇按 county_hint 消歧（当前数据无重名，覆盖该分支）"""
        import app.api.v1.map as map_mod
        fake = {
            "城关": [
                {"county": "甲县", "lng": 106.0, "lat": 26.0},
                {"county": "乙县", "lng": 107.0, "lat": 27.0},
            ]
        }
        monkeypatch.setattr(map_mod, "_TOWNSHIP_CACHE", fake)
        assert map_mod._lookup_township("城关镇", "乙县") == (107.0, 27.0)
        assert map_mod._lookup_township("城关镇") == (106.0, 26.0)
        # 提示的县不在候选里：循环走完仍回退第一个候选
        assert map_mod._lookup_township("城关镇", "丙县") == (106.0, 26.0)

    def test_load_township_missing_file(self, monkeypatch, tmp_path):
        import app.api.v1.map as map_mod
        monkeypatch.setattr(map_mod, "_TOWNSHIP_CACHE", None)
        monkeypatch.setattr(map_mod, "_TOWNSHIP_COORDS_PATH", tmp_path / "missing.json")
        assert map_mod._load_township_coords() == {}

    def test_load_township_dict_entry(self, monkeypatch, tmp_path):
        """单个乡镇也允许写成对象（而非数组）"""
        import app.api.v1.map as map_mod
        path = tmp_path / "t.json"
        path.write_text(
            json.dumps({"townships": {"平浪镇": {"county": "都匀市", "lng": 107.4, "lat": 26.06}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(map_mod, "_TOWNSHIP_CACHE", None)
        monkeypatch.setattr(map_mod, "_TOWNSHIP_COORDS_PATH", path)
        table = map_mod._load_township_coords()
        assert table["平浪"] == [{"county": "都匀市", "lng": 107.4, "lat": 26.06}]


class TestResolveCoords:
    """坐标解析链：已存 → 乡镇 → 县 → 市州 → 兜底"""

    def test_stored(self):
        from app.api.v1.map import _resolve_coords
        assert _resolve_coords(26.5, 107.5, "都匀市", 1, "村") == (107.5, 26.5, False, "stored")

    def test_township_priority_over_county(self):
        from app.api.v1.map import _resolve_coords
        lng, lat, est, src = _resolve_coords(
            None, None, "都匀市", 1, "新龙村", township="平浪镇"
        )
        assert (est, src) == (True, "township")
        # 平浪镇中心约 (107.403, 26.067)，抖动 ±0.004
        assert 107.39 < lng < 107.42 and 26.05 < lat < 26.08

    def test_township_without_county(self):
        from app.api.v1.map import _resolve_coords
        _lng, _lat, est, src = _resolve_coords(None, None, None, 1, "村", township="平浪镇")
        assert (est, src) == (True, "township")

    def test_county_then_city_then_fallback(self):
        from app.api.v1.map import _resolve_coords
        assert _resolve_coords(None, None, "都匀市", 1, "村")[3] == "county"
        assert _resolve_coords(None, None, None, 1, "村", city="黔南布依族苗族自治州")[3] == "city"
        assert _resolve_coords(None, None, None, 1, "村")[3] == "fallback"

    def test_unknown_township_falls_to_county(self):
        from app.api.v1.map import _resolve_coords
        _lng, _lat, est, src = _resolve_coords(
            None, None, "都匀市", 1, "村", township="火星镇"
        )
        assert (est, src) == (True, "county")

    def test_unknown_county_and_city_fall_to_fallback(self):
        from app.api.v1.map import _resolve_coords
        _lng, _lat, est, src = _resolve_coords(
            None, None, "火星县", 1, "村", city="火星州"
        )
        assert (est, src) == (True, "fallback")

    def test_invalid_stored_falls_back(self):
        from app.api.v1.map import _resolve_coords
        lng, lat, est, src = _resolve_coords(0.0, 0.0, "都匀市", 1, "村", township="平浪镇")
        assert (est, src) == (True, "township")
        assert 107.39 < lng < 107.42

    def test_two_villages_same_township_are_distinct(self):
        """同一乡镇的两个村不能落在同一点（否则标记重叠、看起来像少了一个）"""
        from app.api.v1.map import _resolve_coords
        a = _resolve_coords(None, None, "都匀市", 1, "新龙村", township="平浪镇")
        b = _resolve_coords(None, None, "都匀市", 2, "朵罗村", township="平浪镇")
        assert (a[0], a[1]) != (b[0], b[1])

    def test_legacy_wrapper_returns_three_tuple(self):
        from app.api.v1.map import _get_coords
        result = _get_coords(26.5, 107.5, "都匀市", 1, "村")
        assert result == (107.5, 26.5, False)


class TestHaversine:
    def test_zero_distance(self):
        from app.api.v1.map import _haversine
        d = _haversine(107.5, 26.3, 107.5, 26.3)
        assert d == 0.0

    def test_known_distance(self):
        from app.api.v1.map import _haversine
        d = _haversine(107.5, 26.3, 108.0, 26.3)
        assert 45 < d < 55  # ~49km at this latitude

    def test_symmetry(self):
        from app.api.v1.map import _haversine
        d1 = _haversine(107.0, 26.0, 108.0, 27.0)
        d2 = _haversine(108.0, 27.0, 107.0, 26.0)
        assert abs(d1 - d2) < 0.001

    def test_large_distance(self):
        from app.api.v1.map import _haversine
        d = _haversine(0, 0, 180, 0)
        assert 20000 < d < 21000  # half circumference ~20015km


class TestEstimateTravel:
    def test_under_one_hour(self):
        from app.api.v1.map import _estimate_travel
        road_km, hours, display = _estimate_travel(10)
        assert road_km == 14.0
        assert "min" in display
        assert "h" not in display

    def test_over_one_hour(self):
        from app.api.v1.map import _estimate_travel
        road_km, hours, display = _estimate_travel(80)
        assert road_km == 112.0
        assert "h" in display

    def test_zero_distance(self):
        from app.api.v1.map import _estimate_travel
        road_km, hours, display = _estimate_travel(0)
        assert road_km == 0.0
        assert hours == 0.0
        assert "0min" in display

    def test_road_factor_14(self):
        from app.api.v1.map import _estimate_travel
        road_km, _, _ = _estimate_travel(100)
        assert road_km == 140.0


class TestInvalidateMapCache:
    def test_cache_cleared_when_available(self):
        with patch("app.api.v1.map._map_cache") as mock_cache:
            from app.api.v1.map import invalidate_map_cache
            invalidate_map_cache()
            mock_cache.clear.assert_called_once()

    def test_cache_none_does_not_crash(self):
        from app.api.v1.map import invalidate_map_cache
        with patch("app.api.v1.map._map_cache", None):
            invalidate_map_cache()  # should not raise


# ── API endpoint tests ───────────────────────────────────────────────

class TestGetMapConfig:
    def test_requires_auth(self, client):
        """地图配置接口需要认证"""
        resp = client.get(f"{BASE}/config")
        assert resp.status_code == 401

    def test_success_with_auth(self, client_with_mocked_auth):
        """认证后可获取地图配置"""
        resp = client_with_mocked_auth.get(f"{BASE}/config")
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert "data" in data


class TestGetMapMarkers:
    def test_requires_auth(self, client):
        resp = client.get(f"{BASE}/markers")
        assert resp.status_code == 401

    def test_all_marker_types(self, client_with_mocked_auth):
        resp = client_with_mocked_auth.get(f"{BASE}/markers")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert "villages" in data
        assert "schools" in data

    def test_villages_only(self, client_with_mocked_auth):
        # 管理员用户经真实 get_org_scope 依赖获得 is_admin 全量数据权限，
        # 直接走测试库即可（与 test_all_marker_types 一致）
        resp = client_with_mocked_auth.get(f"{BASE}/markers", params={"marker_type": "villages"})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert "villages" in data
        assert "schools" not in data

    def test_schools_only(self, client_with_mocked_auth):
        resp = client_with_mocked_auth.get(f"{BASE}/markers", params={"marker_type": "schools"})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert "schools" in data
        assert "villages" not in data


class TestGetCountyCoordinates:
    def test_success(self, client):
        resp = client.get(f"{BASE}/county-coords")
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert "center" in data
        assert "counties" in data
        assert "都匀市" in data["counties"]
        assert "都匀" not in data["counties"]  # should only contain full names with 县/市

    def test_covers_all_counties_and_prefectures(self, client):
        resp = client.get(f"{BASE}/county-coords")
        data = resp.json()["data"]
        assert len(data["counties"]) == 88
        assert len(data["prefectures"]) == 9
        assert "南明区" in data["counties"]
        assert "兴义市" in data["counties"]
        assert "贵阳市" in data["prefectures"]
        entry = data["counties"]["南明区"]
        assert entry["prefecture"] == "贵阳市"


class TestGetRegions:
    def test_success_without_auth(self, client):
        """行政区划接口无需认证，直接返回数据"""
        resp = client.get(f"{BASE}/regions")
        assert resp.status_code == 200
        data = resp.json()
        assert "success" in data or "items" in data or isinstance(data, list)


class TestUpdateMarkerCoordinates:
    def test_requires_auth(self, client):
        resp = client.put(f"{BASE}/markers/village/1/coordinates", json={"latitude": 26.5, "longitude": 107.5})
        assert resp.status_code == 401

    def test_regular_user_forbidden(self, client_with_regular_user_auth):
        resp = client_with_regular_user_auth.put(
            f"{BASE}/markers/village/1/coordinates", json={"latitude": 26.5, "longitude": 107.5}
        )
        assert resp.status_code == 403

    def test_invalid_coordinates(self, client_with_mocked_auth):
        resp = client_with_mocked_auth.put(
            f"{BASE}/markers/village/1/coordinates", json={"latitude": 200, "longitude": 107.5}
        )
        assert resp.status_code == 400

    def test_village_not_found(self, client_with_mocked_auth):
        with patch("app.api.v1.map.get_db") as mock_get_db:
            mock_db = MagicMock()
            mock_get_db.return_value = mock_db
            mock_db.query.return_value.filter.return_value.first.return_value = None
            resp = client_with_mocked_auth.put(
                f"{BASE}/markers/village/999/coordinates", json={"latitude": 26.5, "longitude": 107.5}
            )
            assert resp.status_code == 404

    def test_school_not_found(self, client_with_mocked_auth):
        from app.models.school import School
        mock_db = MagicMock()
        def query_side(model):
            q = MagicMock()
            f = MagicMock()
            f.first.return_value = None
            q.filter.return_value = f
            return q
        mock_db.query.side_effect = query_side

        with patch("app.api.v1.map.get_db") as mock_get_db:
            mock_get_db.return_value = mock_db
            resp = client_with_mocked_auth.put(
                f"{BASE}/markers/school/999/coordinates", json={"latitude": 26.5, "longitude": 107.5}
            )
            assert resp.status_code == 404

    def test_invalid_marker_type(self, client_with_mocked_auth):
        with patch("app.api.v1.map.get_db") as mock_get_db:
            mock_get_db.return_value = MagicMock()
            resp = client_with_mocked_auth.put(
                f"{BASE}/markers/invalid/1/coordinates", json={"latitude": 26.5, "longitude": 107.5}
            )
            assert resp.status_code == 400

    def test_village_success(self, client_with_mocked_auth):
        from app.core.database import get_db

        mock_village = MagicMock()
        mock_village.id = 1

        db_query = MagicMock()
        db_filter = MagicMock()
        db_filter.first.return_value = mock_village
        db_query.filter.return_value = db_filter

        mock_db = MagicMock()
        mock_db.query.return_value = db_query

        original_override = client_with_mocked_auth.app.dependency_overrides.get(get_db)
        client_with_mocked_auth.app.dependency_overrides[get_db] = lambda: mock_db
        try:
            with patch("app.api.v1.map._map_cache", None):
                resp = client_with_mocked_auth.put(
                    f"{BASE}/markers/village/1/coordinates", json={"latitude": 26.5, "longitude": 107.5}
                )
                assert resp.status_code == 200
                assert resp.json()["success"] is True
                assert mock_village.latitude == 26.5
                assert mock_village.longitude == 107.5
                # safe_commit + write_work_log 可能导致多次 commit
                assert mock_db.commit.call_count >= 1
        finally:
            if original_override:
                client_with_mocked_auth.app.dependency_overrides[get_db] = original_override
            else:
                del client_with_mocked_auth.app.dependency_overrides[get_db]

    def test_school_success(self, client_with_mocked_auth):
        from app.core.database import get_db

        mock_school = MagicMock()
        mock_school.id = 1

        from app.models.school import School
        db_query = MagicMock()
        db_filter = MagicMock()
        db_filter.first.return_value = mock_school
        db_query.filter.return_value = db_filter

        mock_db = MagicMock()
        mock_db.query.return_value = db_query

        original_override = client_with_mocked_auth.app.dependency_overrides.get(get_db)
        client_with_mocked_auth.app.dependency_overrides[get_db] = lambda: mock_db
        try:
            with patch("app.api.v1.map._map_cache", None):
                resp = client_with_mocked_auth.put(
                    f"{BASE}/markers/school/1/coordinates", json={"latitude": 26.5, "longitude": 107.5}
                )
                assert resp.status_code == 200
                assert mock_school.latitude == 26.5
        finally:
            if original_override:
                client_with_mocked_auth.app.dependency_overrides[get_db] = original_override
            else:
                del client_with_mocked_auth.app.dependency_overrides[get_db]


class TestGetDistances:
    def test_requires_auth(self, client):
        resp = client.get(f"{BASE}/distances")
        assert resp.status_code == 401

    def test_success_with_cache(self, client_with_mocked_auth):
        mock_cache = MagicMock()
        mock_cache.get.return_value = {"cached": True}
        mock_cache.set.return_value = None

        # 缓存命中时端点直接返回缓存内容，不会触达数据库/数据权限
        with patch("app.api.v1.map._map_cache", mock_cache):
            resp = client_with_mocked_auth.get(f"{BASE}/distances")
            assert resp.status_code == 200
            assert resp.json()["cached"] is True

    def test_success_no_cache(self, client_with_mocked_auth):
        # _map_cache=None 时走真实测试库（空表），返回完整结构
        with patch("app.api.v1.map._map_cache", None):
            resp = client_with_mocked_auth.get(f"{BASE}/distances")
            assert resp.status_code == 200
            data = resp.json()["data"]
            assert "base" in data
            assert "villages" in data
            assert "schools" in data
            assert "county_distances" in data
            # county_distances should only include full names
            county_names = [c["county"] for c in data["county_distances"]]
            assert "都匀市" in county_names
            assert "都匀" not in county_names


class TestGetTileInfo:
    def test_tiles_not_available(self, client, tmp_path):
        with patch("app.api.v1.map.TILES_DIR", tmp_path / "absent"):
            resp = client.get(f"{BASE}/tile-info")
            assert resp.status_code == 200
            data = resp.json()["data"]
            assert data["available"] is False
            assert data["tileCount"] == 0
            assert data["manifest"] is None

    def test_tiles_available(self, client, tmp_path):
        (tmp_path / "not-a-zoom").mkdir()
        with patch("app.api.v1.map.TILES_DIR", tmp_path):
            resp = client.get(f"{BASE}/tile-info")
            assert resp.status_code == 200
            data = resp.json()["data"]
            assert data["available"] is False
            assert data["zoomLevels"] == []
            assert data["dir"] == tmp_path.name


class TestServeTile:
    def test_tile_found(self, client):
        import tempfile
        from pathlib import Path as _Path
        tmp = tempfile.mkdtemp()
        tiles_path = _Path(tmp)
        (tiles_path / "10" / "512").mkdir(parents=True)
        (tiles_path / "10" / "512" / "256.png").write_text("fake-png")
        with patch("app.api.v1.map.TILES_DIR", tiles_path):
            resp = client.get(f"{BASE}/tiles/10/512/256.png")
            assert resp.status_code == 200

    def test_tile_not_found(self, client):
        import tempfile
        from pathlib import Path as _Path
        tmp = tempfile.mkdtemp()
        tiles_path = _Path(tmp)
        (tiles_path / "10" / "512").mkdir(parents=True)
        (tiles_path / "10" / "512" / "256.png").write_text("fake-png")
        with patch("app.api.v1.map.TILES_DIR", tiles_path):
            resp = client.get(f"{BASE}/tiles/10/512/999.png")
            assert resp.status_code == 404

    def test_path_traversal_blocked(self, client):
        """Simulate a resolved path outside TILES_DIR via mock."""
        from pathlib import Path as _Path
        mock_tiles = MagicMock()
        mock_tiles.resolve.return_value = _Path("C:\\safe\\tiles")

        level1 = MagicMock()
        level2 = MagicMock()
        tile_path = MagicMock()
        tile_path.resolve.return_value = _Path("C:\\outside\\evil.png")
        tile_path.is_file.return_value = True
        mock_tiles.__truediv__.return_value = level1
        level1.__truediv__.return_value = level2
        level2.__truediv__.return_value = tile_path

        with patch("app.api.v1.map.TILES_DIR", mock_tiles):
            resp = client.get(f"{BASE}/tiles/1/2/3.png")
            assert resp.status_code == 400


# ── _valid_bbox 防御分支 ─────────────────────────────────────────────
# 该函数把外部传入的 bbox 转成 Leaflet bounds。只校验长度不够：
# bool 是 int 子类，NaN 与 ±inf 都是"看起来合法"的 float，但它们传给前端
# 后表现为地图不显示 / 异常缩放。以下用例逐个钉死三类拒绝分支。
# 注意：offline_map_service 另有一个同名 _valid_bbox（已有测试），两者不可混。


class TestValidBbox:
    @staticmethod
    def _fn():
        from app.api.v1.map import _valid_bbox

        return _valid_bbox

    def test_accepts_four_finite_numbers(self):
        fn = self._fn()
        assert fn([103.6, 24.6, 109.6, 29.2]) is True
        assert fn((103.6, 24.6, 109.6, 29.2)) is True
        assert fn([0, 0, 0, 0]) is True
        assert fn([-179.9, -89.9, 179.9, 89.9]) is True

    def test_rejects_wrong_length_or_container(self):
        fn = self._fn()
        assert fn([1, 2, 3]) is False
        assert fn([1, 2, 3, 4, 5]) is False
        assert fn("not-a-list") is False
        assert fn(None) is False

    def test_rejects_bool_even_though_bool_is_int_subclass(self):
        """True/False 是 int 子类，不显式排除就会被当成坐标 1/0。"""
        fn = self._fn()
        assert fn([True, 24.6, 109.6, 29.2]) is False
        assert fn([103.6, False, 109.6, 29.2]) is False
        assert fn([103.6, 24.6, 109.6, True]) is False

    def test_rejects_non_numeric(self):
        fn = self._fn()
        assert fn(["103.6", 24.6, 109.6, 29.2]) is False
        assert fn([None, 24.6, 109.6, 29.2]) is False
        assert fn([{}, 24.6, 109.6, 29.2]) is False

    def test_rejects_nan(self):
        """NaN != NaN 是最便宜的 NaN 判定；NaN 角点会让 bounds 失效。"""
        fn = self._fn()
        assert fn([float("nan"), 24.6, 109.6, 29.2]) is False
        assert fn([103.6, float("nan"), 109.6, 29.2]) is False

    def test_rejects_infinity(self):
        fn = self._fn()
        assert fn([float("inf"), 24.6, 109.6, 29.2]) is False
        assert fn([103.6, float("-inf"), 109.6, 29.2]) is False
        assert fn([103.6, 24.6, 109.6, float("inf")]) is False
