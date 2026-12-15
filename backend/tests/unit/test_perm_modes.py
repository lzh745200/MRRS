# -*- coding: utf-8 -*-
"""权限守卫模式集中读取（perm_modes）单测：三态 + 非法值 + 模块灰度。"""

from types import SimpleNamespace

import pytest

from app.core import perm_modes as pm


class TestNormalize:
    def test_valid_modes(self):
        assert pm.normalize_mode("off") == "off"
        assert pm.normalize_mode(" shadow ") == "shadow"
        assert pm.normalize_mode("ENFORCE") == "enforce"

    def test_invalid_and_empty_fall_back(self):
        assert pm.normalize_mode("on") == "off"
        assert pm.normalize_mode("") == "off"
        assert pm.normalize_mode(None) == "off"

    def test_custom_default_used_when_valid(self):
        assert pm.normalize_mode("bogus", "shadow") == "shadow"

    def test_invalid_default_falls_back_off(self):
        assert pm.normalize_mode("bogus", "bad-default") == "off"


class TestReadSettings:
    def _patch(self, monkeypatch, **kwargs):
        monkeypatch.setattr("app.core.config.settings", SimpleNamespace(**kwargs))

    def test_defaults(self, monkeypatch):
        self._patch(monkeypatch)
        assert pm.grant_mode() == "off"
        assert pm.action_mode() == "shadow"
        assert pm.read_mode() == "off"

    def test_explicit_modes(self, monkeypatch):
        self._patch(monkeypatch, GRANT_GUARD_MODE="shadow", ACTION_GUARD_MODE="enforce",
                    READ_GUARD_MODE="shadow")
        assert pm.grant_mode() == "shadow"
        assert pm.action_mode() == "enforce"
        assert pm.read_mode() == "shadow"

    def test_invalid_values_fall_back(self, monkeypatch):
        self._patch(monkeypatch, GRANT_GUARD_MODE="x", ACTION_GUARD_MODE="y",
                    READ_GUARD_MODE="z")
        assert pm.grant_mode() == "off"
        assert pm.action_mode() == "shadow"
        assert pm.read_mode() == "off"


class TestEnforceModules:
    def _patch(self, monkeypatch, value):
        monkeypatch.setattr("app.core.config.settings", SimpleNamespace(PERM_ENFORCE_MODULES=value))

    def test_empty_or_missing(self, monkeypatch):
        monkeypatch.setattr("app.core.config.settings", SimpleNamespace())
        assert pm.enforce_modules() == frozenset()

    def test_comma_semicolon_and_whitespace(self, monkeypatch):
        self._patch(monkeypatch, " villages ; projects,task ,, ")
        assert pm.enforce_modules() == frozenset({"villages", "projects", "task"})

    def test_iterable_value(self, monkeypatch):
        self._patch(monkeypatch, ["villages", " projects "])
        assert pm.enforce_modules() == frozenset({"villages", "projects"})


class TestEffectiveMode:
    @pytest.mark.parametrize("base,expected", [("off", "off"), ("enforce", "enforce")])
    def test_non_shadow_unchanged_even_if_module_listed(self, base, expected):
        assert pm.effective_mode(base, "villages", {"villages"}) == expected

    def test_shadow_module_listed_becomes_enforce(self):
        assert pm.effective_mode("shadow", "villages", {"villages"}) == "enforce"

    def test_shadow_module_not_listed_stays_shadow(self):
        assert pm.effective_mode("shadow", "villages", {"projects"}) == "shadow"

    def test_shadow_without_module_stays_shadow(self):
        assert pm.effective_mode("shadow", None, {"villages"}) == "shadow"

    def test_reads_configured_gray_list_when_omitted(self, monkeypatch):
        monkeypatch.setattr("app.core.config.settings",
                            SimpleNamespace(ACTION_GUARD_MODE="shadow",
                                            PERM_ENFORCE_MODULES="villages"))
        assert pm.action_mode_for("villages") == "enforce"
        assert pm.action_mode_for("projects") == "shadow"

    def test_invalid_base_falls_back_off(self):
        assert pm.effective_mode("nonsense", "villages", {"villages"}) == "off"

    def test_read_mode_for(self, monkeypatch):
        monkeypatch.setattr("app.core.config.settings",
                            SimpleNamespace(READ_GUARD_MODE="shadow",
                                            PERM_ENFORCE_MODULES="projects"))
        assert pm.read_mode_for("projects") == "enforce"
        assert pm.read_mode_for("villages") == "shadow"
