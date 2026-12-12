"""从 OneBot 原始消息段中完整解析命令，不读取配置库或用户资料。"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..models.command import ParsedCommand
from ..models.errors import CommandSyntaxError
from .preferences import OPTIONS

_AT_TOKEN = re.compile(r"<@([0-9]+)>")
_INVITE_ID = re.compile(r"[0-9]{1,20}")
_PAGE = re.compile(r"[1-9][0-9]{0,5}")
# 需要 @ 一个人的指令。
_TARGET_ACTIONS = frozenset(
    {
        "steal_wife",
        "steal_husband",
        "steal_member",
        "force_member",
        "gift_wife",
        "gift_husband",
        "gift_member",
        "query_affection",
    }
)
_PLAIN_AT = "要用 QQ 的 @ 功能选人（输入 @ 后从列表里点选），手打的“@名字”识别不了。"
_NO_EXTRA = "这个指令不需要 @ 别人，也不用加其他内容，直接发送关键词就行。"
_UNSUPPORTED = "指令里不能带图片、表情等内容，请只发文字。"


@dataclass(frozen=True, slots=True)
class _Part:
    kind: str
    value: str


def parse_command(
    segments: Sequence[Mapping[str, Any]],
    keywords: Mapping[str, Sequence[str]],
    *,
    bot_ids: set[str] | frozenset[str] = frozenset(),
    prefixes: Sequence[str] = (),
    allow_bare: bool = True,
    allow_leading_bot_mention: bool = True,
    allow_prefix: bool = True,
    replied_id: str | None = None,
) -> ParsedCommand | None:
    """解析一条消息。普通聊天返回 None，命中关键词但格式错误则报错。

    需要 @ 一个人的指令没有 @ 任何人时，把 ``replied_id``（被回复者）当作目标。
    """

    parts = _parts(segments)
    while parts and parts[0].kind == "reply":
        parts.pop(0)
    if not parts:
        return None

    # 固定管理命令不依赖可配置裸关键词或宿主前缀。
    admin_parts = parts.copy()
    if (
        admin_parts[0].kind == "at"
        and admin_parts[0].value in bot_ids
        and allow_leading_bot_mention
    ):
        admin_parts.pop(0)
        _trim_leading_text(admin_parts)
    if admin_parts and all(part.kind == "text" for part in admin_parts):
        raw_text = "".join(part.value for part in admin_parts).strip()
        admin_match = re.fullmatch(r"/设置老婆(?:\s+(.*))?", raw_text)
        if admin_match:
            name = (admin_match.group(1) or "").strip()
            if not name or len(name) > 80:
                raise CommandSyntaxError("请填写 1～80 字符的角色名或别名。")
            return ParsedCommand("set_wife", argument=name)

    if (
        parts[0].kind == "at"
        and parts[0].value in bot_ids
        and allow_leading_bot_mention
    ):
        parts.pop(0)
        _trim_leading_text(parts)
    prefix_set = tuple(
        sorted((item for item in prefixes if item), key=len, reverse=True)
    )
    if allow_prefix:
        _consume_prefix(parts, prefix_set)
        if (
            parts
            and parts[0].kind == "at"
            and parts[0].value in bot_ids
            and allow_leading_bot_mention
        ):
            parts.pop(0)
            _trim_leading_text(parts)
            _consume_prefix(parts, prefix_set)
    leading_target: str | None = None
    if parts and parts[0].kind == "at" and parts[0].value not in bot_ids:
        leading_target = parts.pop(0).value
        _trim_leading_text(parts)
    if not allow_bare and not _was_triggered(
        segments, bot_ids, prefix_set, allow_leading_bot_mention
    ):
        return None

    rendered = "".join(_render(part) for part in parts).strip()
    if not rendered:
        return None
    candidates: list[tuple[str, str]] = []
    for action, aliases in keywords.items():
        for alias in aliases:
            if rendered == alias or rendered.startswith((alias + " ", alias + "<@")):
                candidates.append((alias, action))
            elif action in _TARGET_ACTIONS and rendered.startswith(alias + "@"):
                # “强娶@某人”这种手打的 @：识别出来后提示改用真正的 @。
                candidates.append((alias, action))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (len(item[0]), item[0]), reverse=True)
    longest = len(candidates[0][0])
    matches = [(alias, action) for alias, action in candidates if len(alias) == longest]
    if len({action for _, action in matches}) > 1:
        raise CommandSyntaxError("这条命令的关键词存在配置冲突，请联系管理员。")
    alias, action = matches[0]
    suffix = rendered[len(alias) :].strip()
    if leading_target is not None:
        if action == "draw_member":
            # “@某人 娶群友”多半是想娶这个人：引导改用强娶。
            force = keywords.get("force_member") or ("强娶",)
            raise CommandSyntaxError(
                f"“{alias}”是随机娶一位群友，不能指定人；"
                f"想娶 ta 请发送“{force[0]} @ta”。"
            )
        if action not in _TARGET_ACTIONS:
            # 其余指令前面 @ 了别人按聊天处理（也可能是在叫别的机器人）。
            return None
        suffix = f"<@{leading_target}>" + (f" {suffix}" if suffix else "")
    mentions = sum(part.kind == "at" for part in parts) + int(
        leading_target is not None
    )
    if (
        replied_id
        and replied_id not in bot_ids
        and action in _TARGET_ACTIONS
        and not mentions
        and not any(mark in suffix for mark in "@＠")
    ):
        suffix = f"<@{replied_id}>" + (f" {suffix}" if suffix else "")
        mentions = 1
    if action == "query_affection" and mentions != 1:
        raise CommandSyntaxError(
            f"请在“{alias}”后面 @ 一个人（输入 @ 后从列表里点选），例如：{alias} @某人"
        )
    return _parse_action(action, suffix, alias)


def _parts(segments: Sequence[Mapping[str, Any]]) -> list[_Part]:
    result: list[_Part] = []
    for segment in segments:
        kind = segment.get("type")
        data = segment.get("data", {})
        if kind == "text":
            value = data.get("text", "") if isinstance(data, Mapping) else ""
            if not isinstance(value, str):
                raise CommandSyntaxError("消息文本格式无效。")
            result.append(_Part("text", value))
        elif kind == "at":
            qq = data.get("qq") if isinstance(data, Mapping) else None
            if qq == "all":
                result.append(_Part("at_other", "all"))
            elif qq is not None and str(qq).isdecimal():
                result.append(_Part("at", str(qq)))
            else:
                result.append(_Part("at_other", ""))
        elif kind == "reply":
            result.append(_Part("reply", ""))
        else:
            result.append(_Part("other", str(kind or "unknown")))
    return result


def _consume_prefix(parts: list[_Part], prefixes: Sequence[str]) -> bool:
    _trim_leading_text(parts)
    if not parts or parts[0].kind != "text":
        return False
    text = parts[0].value
    for prefix in prefixes:
        if text.startswith(prefix):
            parts[0] = _Part("text", text[len(prefix) :])
            _trim_leading_text(parts)
            return True
    return False


def _trim_leading_text(parts: list[_Part]) -> None:
    while parts and parts[0].kind == "text":
        value = parts[0].value.lstrip()
        if value:
            parts[0] = _Part("text", value)
            return
        parts.pop(0)


def _was_triggered(
    segments: Sequence[Mapping[str, Any]],
    bot_ids: set[str] | frozenset[str],
    prefixes: Sequence[str],
    allow_leading_bot_mention: bool,
) -> bool:
    """关闭裸关键词时，消息须以 @机器人（已允许时）或命令前缀开头。"""

    parts = _parts(segments)
    while parts and parts[0].kind == "reply":
        parts.pop(0)
    if parts and parts[0].kind == "at" and parts[0].value in bot_ids:
        if allow_leading_bot_mention:
            return True
        parts.pop(0)
        _trim_leading_text(parts)
    return bool(
        parts
        and parts[0].kind == "text"
        and any(parts[0].value.startswith(prefix) for prefix in prefixes)
    )


def _render(part: _Part) -> str:
    if part.kind == "text":
        return part.value
    if part.kind == "at":
        return f"<@{part.value}>"
    if part.kind == "reply":
        return ""
    return "<UNSUPPORTED_SEGMENT>"


def _parse_action(action: str, suffix: str, alias: str = "") -> ParsedCommand:
    if action not in _TARGET_ACTIONS | {
        "divorce_character",
        "divorce_wife",
        "divorce_husband",
        "divorce_member",
    }:
        if "<UNSUPPORTED_SEGMENT>" in suffix:
            raise CommandSyntaxError(_UNSUPPORTED)
        if "<@" in suffix:
            raise CommandSyntaxError(_NO_EXTRA)
    if action in {"draw_wife", "draw_husband"}:
        return ParsedCommand(action, argument=suffix or None)
    if action == "force_member":
        target, _argument = _target_and_argument(
            suffix, optional_argument=False, alias=alias
        )
        return ParsedCommand(action, target_user_id=target)
    if action == "character_info":
        if not suffix or len(suffix) > 80:
            raise CommandSyntaxError("请填写 1～80 字符的角色名、别名或 #ID。")
        return ParsedCommand(action, argument=suffix)
    if action == "character_list":
        # “角色列表 [老婆|老公|角色池名] [页码]”。
        words = suffix.split()
        page = int(words.pop()) if words and _PAGE.fullmatch(words[-1]) else None
        return ParsedCommand(action, argument=" ".join(words) or None, page=page)
    if action == "my_settings":
        return ParsedCommand(action, argument=_preference(suffix, alias))
    if action in {"draw_member", "my_status", "help", "group_stats", "group_rules"}:
        _no_suffix(action, suffix)
        return ParsedCommand(action)
    if action == "my_collection":
        # 可选参数限定玩法：老婆 / 老公；省略时两种都显示。
        if suffix and suffix not in {"老婆", "老公"}:
            raise CommandSyntaxError("图鉴只接受“老婆”或“老公”作为参数。")
        return ParsedCommand(action, argument=suffix or None)
    if action == "query_affection":
        target, rest = _leading_at(suffix)
        if target is None or rest:
            raise CommandSyntaxError(f"“{alias}”只需要 @ 一个人，后面不用再写别的。")
        return ParsedCommand(action, target_user_id=target)
    if action in {
        "list_characters",
        "list_husband",
        "list_members",
        "rank_intimacy",
        "rank_my_intimacy",
        "rank_activity",
        "rank_force",
    }:
        if not suffix:
            return ParsedCommand(action)
        if not _PAGE.fullmatch(suffix):
            raise CommandSyntaxError("页码必须是正整数。")
        return ParsedCommand(action, page=int(suffix))
    if action in {"gift_accept", "gift_reject", "gift_cancel"}:
        if not suffix:
            return ParsedCommand(action)
        if not _INVITE_ID.fullmatch(suffix):
            raise CommandSyntaxError("邀请编号必须是数字。")
        return ParsedCommand(action, argument=suffix)
    if action in {"steal_wife", "steal_husband", "steal_member"}:
        target, argument = _target_and_argument(
            suffix, optional_argument=True, alias=alias
        )
        return ParsedCommand(action, argument=argument, target_user_id=target)
    if action in {"gift_wife", "gift_husband", "gift_member"}:
        target, argument = _target_and_argument(
            suffix, optional_argument=True, alias=alias
        )
        return ParsedCommand(action, argument=argument, target_user_id=target)
    if action in {
        "divorce_character",
        "divorce_wife",
        "divorce_husband",
        "divorce_member",
    }:
        if not suffix:
            return ParsedCommand(action)
        target, rest = _leading_at(suffix)
        if target is not None:
            if rest:
                raise CommandSyntaxError(
                    "@ 了人就不用再写名称；要按名称离婚，去掉 @ 只写名称。"
                )
            return ParsedCommand(action, target_user_id=target)
        if "<UNSUPPORTED_SEGMENT>" in suffix:
            raise CommandSyntaxError(_UNSUPPORTED)
        if "<@" in suffix:
            raise CommandSyntaxError("@ 要紧跟在关键词后面，例如：离婚 @某人")
        return ParsedCommand(action, argument=suffix)
    raise CommandSyntaxError("该命令尚未配置语法。")


def _preference(suffix: str, alias: str) -> str | None:
    """“姻缘设置 上榜 关”解析为 ``show_rank:off``；不带参数时只查看。"""

    if not suffix:
        return None
    labels = {label: key for key, (label, _on, _off) in OPTIONS.items()}
    match = re.fullmatch(r"(.+?)\s*(开启?|关闭?)", suffix)
    if match is None or match.group(1) not in labels:
        raise CommandSyntaxError(
            f"写法：{alias} <{'|'.join(labels)}> <开|关>，例如：{alias} 上榜 关"
        )
    return f"{labels[match.group(1)]}:{'on' if match.group(2)[0] == '开' else 'off'}"


def _target_and_argument(
    suffix: str, *, optional_argument: bool, alias: str = ""
) -> tuple[str, str | None]:
    target, rest = _leading_at(suffix)
    if target is None:
        match = re.match(r"^(.+?)\s*<@([0-9]+)>\s*(.*)$", suffix)
        if not match:
            if "@" in suffix or "＠" in suffix:
                raise CommandSyntaxError(_PLAIN_AT)
            if "<UNSUPPORTED_SEGMENT>" in suffix:
                raise CommandSyntaxError(_UNSUPPORTED)
            raise CommandSyntaxError(
                f"请在“{alias}”后面 @ 一个人（输入 @ 后从列表里点选），"
                f"例如：{alias} @某人"
            )
        before, after = match.group(1).strip(), match.group(3).strip()
        if before and after:
            raise CommandSyntaxError("@ 的前后只能有一处写对象名称或 ID。")
        target, rest = match.group(2), before or after
    argument = rest.strip() or None
    # 群友玩法可以用第二个 @ 指定对象。
    second_at = re.fullmatch(r"<@([0-9]+)>", argument or "")
    if second_at:
        argument = second_at.group(1)
    if argument is not None and "<UNSUPPORTED_SEGMENT>" in argument:
        raise CommandSyntaxError(_UNSUPPORTED)
    if argument is not None and "<@" in argument:
        raise CommandSyntaxError(f"“{alias}”一次只能 @ 一个人。")
    if not optional_argument and argument:
        raise CommandSyntaxError(f"“{alias}”只需要 @ 一个人，后面不用再写别的。")
    return target, argument


def _leading_at(suffix: str) -> tuple[str | None, str]:
    match = re.match(r"^<@([0-9]+)>\s*(.*)$", suffix)
    if not match:
        return None, suffix
    return match.group(1), match.group(2).strip()


def _no_suffix(action: str, suffix: str) -> None:
    if suffix:
        raise CommandSyntaxError(_NO_EXTRA)
