# -*- coding: utf-8 -*-
"""错误文案四段式（app/core/error_messages.py）单测。"""

from app.core.error_messages import (
    DEFAULT_ROLLBACK,
    HELP_TECH,
    LABELS,
    four_part,
)


class TestFourPart:
    def test_shape_and_labels(self):
        text = four_part("出了什么事", "这样处理")
        lines = text.split("\n")
        assert len(lines) == 4
        assert lines[0] == LABELS[0] + "出了什么事"
        assert lines[1] == LABELS[1] + "这样处理"
        assert lines[2] == LABELS[2] + HELP_TECH
        assert lines[3] == LABELS[3] + DEFAULT_ROLLBACK

    def test_custom_help_and_rollback(self):
        text = four_part("a", "b", "本机管理员", "不可回退")
        assert text.endswith("【找谁求助】本机管理员\n【能否回退】不可回退")

    def test_default_rollback_never_empty(self):
        assert DEFAULT_ROLLBACK in four_part("a", "b")
