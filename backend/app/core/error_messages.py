# -*- coding: utf-8 -*-
"""错误文案四段式（管理员支持能力 §4 / S5）。

统一格式：段间用换行分隔，段首标签固定四个，前端 ``ErrorDialog`` 按标签拆成
四段展示；缺标签（旧文案）整体归入「发生了什么」，不报错、不丢字。

    【发生了什么】…
    【下一步怎么做】…
    【找谁求助】…
    【能否回退】…

约束（见方案 §4.5.2）：
- 不改 HTTP 状态码；不把异常类名 / 堆栈写进 detail；
- detail 仍为单个字符串；同一场景文案只在此定义一次；
- 日志与审计仍写原文。
"""

#: 求助对象（与方案 §4.5.1 的"找谁求助选角色规则"一致）
HELP_TECH = "技术支持"
HELP_ADMIN = "本机管理员"
HELP_SUPER_ADMIN = "本机超级管理员"
HELP_UPPER = "上级管理员"
HELP_NONE = "无需求助"

#: 无法判断回退性时的默认值（§4.4：禁止留空）
DEFAULT_ROLLBACK = "无需回退（未做任何改动）"

#: 四个段首标签（前端按此拆分，不得改写）
LABELS = ("【发生了什么】", "【下一步怎么做】", "【找谁求助】", "【能否回退】")


def four_part(
    what: str,
    next_step: str,
    help_: str = HELP_TECH,
    rollback: str = DEFAULT_ROLLBACK,
) -> str:
    """拼装四段式文案（段间用 ``\\n`` 分隔，段首标签固定）。"""
    return "\n".join(
        [
            LABELS[0] + what,
            LABELS[1] + next_step,
            LABELS[2] + help_,
            LABELS[3] + rollback,
        ]
    )
