# -*- coding: utf-8 -*-
"""宽提交钩子（pre_commit_hooks.evaluate_broad_commit）单测。"""

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]


def _load():
    name = "pre_commit_hooks_t"
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / "pre_commit_hooks.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def test_allow_conventional_commit():
    hooks = _load()
    assert hooks.evaluate_broad_commit(3, "feat(map): 优化显示") is None
    assert hooks.evaluate_broad_commit(3, "fix: bug") is None
    assert hooks.evaluate_broad_commit(3, "chore(release)!: v1.20.0") is None
    assert hooks.evaluate_broad_commit(3, 'Merge branch "main"') is None
    assert hooks.evaluate_broad_commit(3, 'Revert "fix: x"') is None


def test_broad_files_require_allow_broad():
    hooks = _load()
    problem = hooks.evaluate_broad_commit(16, "feat(x): big")
    assert problem and "暂存文件数" in problem
    assert hooks.evaluate_broad_commit(16, "feat(x): big --allow-broad") is None


def test_non_conventional_subject_rejected():
    hooks = _load()
    problem = hooks.evaluate_broad_commit(2, "update stuff")
    assert problem and "约定前缀" in problem
    assert hooks.evaluate_broad_commit(2, "") is None


def test_staged_files_count_parses_git_output(monkeypatch):
    hooks = _load()
    monkeypatch.setattr(hooks.subprocess, "run", lambda *a, **k: SimpleNamespace(
        stdout="a.py\nb.py\n\n"))
    assert hooks.staged_files_count() == 2
