"""v1.19.12 多数据空间：token_manager / database / config / system.__init__ 缺口补测。

全部为真实分支补测，不修改被测源码；``system/__init__.py`` 的顶层 import 异常分支
通过在独立命名空间按原文件行号执行对应代码段来覆盖，避免 ``importlib.reload`` 影响全局模块。
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import jwt
import pytest

from app.core import token_manager as tm
from app.core.space_context import current_space

SPACE_ID = "sp_0123456789abcdef"


def _make_jwt(payload: dict) -> str:
    secret = tm._get_secret_key()
    alg = tm._get_algorithm()
    data = {
        "sub": "tester",
        "type": "access",
        "exp": datetime.now(timezone.utc) + timedelta(minutes=30),
        "jti": "jti-test-001",
    }
    data.update(payload)
    return jwt.encode(data, secret, algorithm=alg)


class TestPersistRevocationNonDefault:
    def test_persist_revocation_uses_space_session(self, monkeypatch):
        from app.core import token_blacklist

        sessions = []
        added = []

        @contextmanager
        def fake_space_session(space_id=None):
            db = MagicMock(name=f"db-{space_id}")
            sessions.append((space_id, db))
            yield db

        monkeypatch.setattr(
            "app.core.space_registry.space_session", fake_space_session
        )
        monkeypatch.setattr(
            token_blacklist,
            "add_to_db",
            lambda jti, db, *, reason, expires_at, user_id: added.append(
                (jti, db, reason, user_id)
            ),
        )
        exp = datetime(2027, 1, 1, tzinfo=timezone.utc)
        tm._persist_revocation(
            "jti-space", "logout", expires_at=exp, user_id=42, space_id=SPACE_ID
        )
        assert sessions and sessions[0][0] == SPACE_ID
        assert len(added) == 1
        assert added[0][0] == "jti-space"
        assert added[0][1] is sessions[0][1]
        assert added[0][2] == "logout"
        assert added[0][3] == 42


class TestValidateTokenSpaceBranches:
    def test_invalid_space_claim_rejected(self):
        tok = _make_jwt({"space_id": "not-a-valid-space"})
        ok, payload, err = tm.validate_token(tok)
        assert ok is False
        assert payload is None
        assert "空间标识非法" in (err or "")

    def test_space_missing_or_inactive_rejected(self, monkeypatch):
        from app.core import space_registry as reg

        tok = _make_jwt({"space_id": SPACE_ID})
        monkeypatch.setattr(reg, "get_space", lambda _sid: None)
        ok, _payload, err = tm.validate_token(tok)
        assert ok is False
        assert "不可用" in (err or "")

        monkeypatch.setattr(
            reg,
            "get_space",
            lambda _sid: SimpleNamespace(id=SPACE_ID, status="quarantined"),
        )
        ok2, _p2, err2 = tm.validate_token(tok)
        assert ok2 is False
        assert "不可用" in (err2 or "")


class TestRevokeTokenSpaceBranches:
    def test_revoke_invalid_space_claim_returns_false(self):
        tok = _make_jwt({"space_id": "bad space"})
        assert tm.revoke_token(tok, reason="bad-space") is False

    def test_revoke_non_default_space_passes_space_id(self, monkeypatch):
        from app.core import token_blacklist

        added = []
        persisted = []
        monkeypatch.setattr(
            token_blacklist,
            "add",
            lambda jti, *, expires_at=None, space_id="default": added.append(
                (jti, space_id)
            ),
        )
        monkeypatch.setattr(
            tm,
            "_persist_revocation",
            lambda jti, reason, *, expires_at=None, space_id="default": persisted.append(
                (jti, reason, space_id)
            ),
        )
        tok = _make_jwt({"space_id": SPACE_ID})
        assert tm.revoke_token(tok, reason="refresh_rotation") is True
        assert added == [("jti-test-001", SPACE_ID)]
        assert persisted == [("jti-test-001", "refresh_rotation", SPACE_ID)]


class TestRefreshAccessTokenSpaceBranches:
    @pytest.fixture
    def refresh_harness(self, monkeypatch):
        state = {"payload": {}, "calls": []}
        monkeypatch.setattr(
            tm,
            "validate_token",
            lambda _tok, token_type="access": (True, state["payload"], None),
        )
        monkeypatch.setattr(
            tm, "revoke_token", lambda _tok, reason="": True
        )
        monkeypatch.setattr(
            tm,
            "create_token_pair",
            lambda subject, **kwargs: {"subject": subject, **kwargs},
        )
        return state

    def test_refresh_invalid_space_claim_returns_false(self, refresh_harness):
        refresh_harness["payload"] = {"sub": "u", "space_id": "bad-space"}
        ok, pair, err = tm.refresh_access_token("tok")
        assert ok is False and pair is None
        assert "空间标识非法" in (err or "")

    def test_refresh_non_default_with_carry(self, refresh_harness):
        refresh_harness["payload"] = {
            "sub": "u",
            "space_id": SPACE_ID,
            "token_version": 3,
        }
        ok, pair, err = tm.refresh_access_token("tok")
        assert ok is True and err is None
        assert pair["space_id"] == SPACE_ID
        assert pair["extra_claims"] == {"token_version": 3}

    def test_refresh_non_default_without_carry(self, refresh_harness):
        refresh_harness["payload"] = {"sub": "u", "space_id": SPACE_ID}
        ok, pair, err = tm.refresh_access_token("tok")
        assert ok is True and err is None
        assert pair == {"subject": "u", "space_id": SPACE_ID}
        assert "extra_claims" not in pair


class TestGetDbNonDefaultSpace:
    def test_get_db_uses_space_session_outside_default(self, monkeypatch):
        from app.core import database as db_mod
        from app.core import space_registry as reg

        fake_db = MagicMock(name="space-db")
        entered = []

        @contextmanager
        def fake_space_session():
            entered.append(True)
            yield fake_db

        monkeypatch.setattr(reg, "space_session", fake_space_session)
        with current_space(SPACE_ID):
            gen = db_mod.get_db()
            got = next(gen)
            assert got is fake_db
            with pytest.raises(StopIteration):
                next(gen)
        assert entered == [True]


class TestResolveControlPlanePaths:
    """_resolve_control_plane_paths 的绝对/相对路径组合分支。"""

    @staticmethod
    def _call(ctrl_url: str, tmp_path: Path) -> SimpleNamespace:
        from app.core.config import Settings

        abs_root = tmp_path / "abs"
        abs_root.mkdir(parents=True, exist_ok=True)
        ns = SimpleNamespace(
            CONTROL_DATABASE_URL=ctrl_url,
            SPACES_DIR=str(abs_root / "spaces"),
            PII_IMPORT_TMP_DIR=str(abs_root / "tmp"),
            RESET_PASSWORD_NOTICE_FILE=str(abs_root / "notice.txt"),
            RESET_PASSWORD_NOTICE_META=str(abs_root / "notice.meta"),
            RESET_PASSWORD_CONSUMED_MARKER=str(abs_root / "consumed"),
            RESET_PASSWORD_STAGING_FILE=str(abs_root / "staging"),
        )
        Settings._resolve_control_plane_paths(ns, str(tmp_path / "data"))
        return ns

    def test_relative_control_url_absolutized(self, tmp_path):
        ns = self._call("sqlite:///./data/rel_control.db", tmp_path)
        assert ns.CONTROL_DATABASE_URL.startswith("sqlite:///")
        assert not ns.CONTROL_DATABASE_URL.startswith("sqlite:///./")
        assert ns.CONTROL_DATABASE_URL.endswith("/rel_control.db")

    def test_non_relative_control_url_kept_and_abs_fields_kept(self, tmp_path):
        url = "sqlite:////var/lib/mrrs/control.db"
        ns = self._call(url, tmp_path)
        assert ns.CONTROL_DATABASE_URL == url
        # 已是绝对路径：不被改写为 data_dir 下的派生路径
        assert ns.SPACES_DIR == str(tmp_path / "abs" / "spaces")
        assert ns.RESET_PASSWORD_STAGING_FILE == str(tmp_path / "abs" / "staging")


class TestSystemSpacesImportFailure:
    def test_spaces_router_import_error_wrapped(self):
        """在独立命名空间执行原文件第 248–253 行，触发 except → RuntimeError 包装。"""
        init_file = Path(__file__).resolve().parents[2] / "app" / "api" / "v1" / "system" / "__init__.py"
        lines = init_file.read_text(encoding="utf-8").splitlines()
        # 保留 1..247 行号位置（前 247 行以换行占位），保证 coverage 精确记到 250/251 行
        snippet = "\n" * 247 + "\n".join(lines[247:253])

        import builtins

        orig_import = builtins.__import__

        def fake_import(name, globals=None, locals=None, fromlist=(), level=0):
            if name == "app.api.v1.system.spaces":
                raise ImportError("simulated spaces import failure")
            return orig_import(name, globals, locals, fromlist, level)

        ns: dict = {"router": MagicMock(), "logger": MagicMock()}
        orig_import_backup = builtins.__import__
        builtins.__import__ = fake_import
        try:
            with pytest.raises(RuntimeError, match="加载 system.spaces 路由失败"):
                exec(compile(snippet, str(init_file), "exec"), ns)
        finally:
            builtins.__import__ = orig_import_backup
