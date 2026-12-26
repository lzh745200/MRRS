# -*- coding: utf-8 -*-
"""B4：认证响应暴露 principal_type / unit_id（仅接受明确类型，替身属性按旧账号）。"""
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.api.v1.auth import auth as auth_mod


class TestPrincipalFields:
    def test_principal_type_of(self):
        assert auth_mod._principal_type_of(SimpleNamespace(principal_type="center_admin")) == "center_admin"
        assert auth_mod._principal_type_of(SimpleNamespace(principal_type="filler")) == "filler"
        assert auth_mod._principal_type_of(SimpleNamespace(principal_type=None)) is None
        assert auth_mod._principal_type_of(SimpleNamespace(principal_type=123)) is None
        assert auth_mod._principal_type_of(SimpleNamespace()) is None
        assert auth_mod._principal_type_of(MagicMock()) is None

    def test_unit_id_of(self):
        assert auth_mod._unit_id_of(SimpleNamespace(unit_id=5)) == 5
        assert auth_mod._unit_id_of(SimpleNamespace(unit_id=None)) is None
        assert auth_mod._unit_id_of(SimpleNamespace(unit_id=True)) is None
        assert auth_mod._unit_id_of(SimpleNamespace(unit_id="5")) is None
        assert auth_mod._unit_id_of(SimpleNamespace()) is None
        assert auth_mod._unit_id_of(MagicMock()) is None
