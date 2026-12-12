"""供聊天模型调用的查询工具 ``daily_bonds``：只读，只查提问所在的群。"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from astrbot.api import logger
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool, ToolExecResult
from astrbot.core.astr_agent_context import AstrAgentContext
from pydantic import Field
from pydantic.dataclasses import dataclass

from ..models.gameplay import Candidate
from . import game_rules as rules
from .bonds_query import BondsQuery, GroupView
from .command_guide import MODE_NAMES, mode_rules
from .config_schema import TOOL_ACTIONS

TOOL_NAME = "daily_bonds"
RANKINGS = ("intimacy", "activity", "draws", "steals", "characters")
UNAVAILABLE = "仅在已启用“今日姻缘”的 QQ 群内可用。"
_LIMIT = 10
_SOURCES = {
    "draw": "抽取",
    "designated": "指定",
    "gift": "赠送",
    "steal": "抢夺",
    "force": "强娶",
    "admin": "管理员设置",
}


@dataclass
class DailyBondsTool(FunctionTool[AstrAgentContext]):
    name: str = TOOL_NAME
    description: str = (
        "查询本群“今日姻缘”（每日老婆/老公/娶群友）的数据，只读。action："
        "status 某人的关系与剩余次数；lookup 谁持有某角色或群友；pair 两人亲密度；"
        "ranking 排行；recent 最近的抢夺、强娶、离婚、赠送；catalog 角色池或角色详情；"
        "collection 图鉴进度；rules 玩法与指令。不能代替用户抽取或修改。"
    )
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(TOOL_ACTIONS)},
                "target": {
                    "type": "string",
                    "description": "QQ 号、群名片、角色名或池名；省略表示提问者",
                },
                "target2": {
                    "type": "string",
                    "description": "pair 的另一人，省略表示提问者",
                },
                "kind": {
                    "type": "string",
                    "enum": list(RANKINGS),
                    "description": "ranking 的类型",
                },
            },
            "required": ["action"],
        }
    )
    # 返回当前的查询服务；插件未就绪或已停用时返回 None。
    query: Callable[[], Any] | None = Field(default=None, repr=False)

    async def call(
        self, context: ContextWrapper[AstrAgentContext], **kwargs: Any
    ) -> ToolExecResult:
        query = self.query() if self.query else None
        event = context.context.event
        if query is None or event.get_platform_name() != "aiocqhttp":
            return UNAVAILABLE
        group = (event.get_platform_id(), event.get_self_id(), event.get_group_id())
        if not group[2]:
            return UNAVAILABLE
        arguments = {
            key: str(kwargs.get(key) or "").strip()
            for key in ("action", "target", "target2", "kind")
        }
        try:
            return await asyncio.to_thread(
                answer, query, group, str(event.get_sender_id()), arguments
            )
        except Exception:  # noqa: BLE001 - 工具边界：查询失败不能中断模型回复
            logger.exception("今日姻缘：聊天模型查询失败。")
            return "查询失败，请稍后再试。"


class _Reply(Exception):
    """无法继续查询，把说明直接交给模型。"""


def answer(
    query: BondsQuery,
    group: tuple[str, str, str],
    sender_id: str,
    arguments: dict[str, str],
) -> str:
    """身份一律取自消息事件；参数不足或有歧义时返回说明，由模型补齐后重试。"""

    view = query.open(*group, int(time.time()))
    if view is None or not view.config["llm_tool"]["enabled"]:
        return UNAVAILABLE
    if not query.access.user_allowed(view.config, sender_id):
        return "提问者不能使用“今日姻缘”。"
    action = arguments["action"]
    if action not in TOOL_ACTIONS:
        return f"action 只能是：{'、'.join(TOOL_ACTIONS)}。"
    if not view.config["llm_tool"]["actions"][action]:
        return "本群未开放此查询。"
    try:
        return _HANDLERS[action](query, view, sender_id, arguments)
    except _Reply as reply:
        return str(reply)


def _matches(view: GroupView, text: str) -> list[str]:
    """QQ 号或群名片对应的群友：先找完全一致，再找包含。"""

    word = text.lstrip("@＠").strip().casefold()
    if not word:
        return []
    if word in view.names:
        return [word]
    exact = [key for key, name in view.names.items() if name.casefold() == word]
    return exact or [key for key, name in view.names.items() if word in name.casefold()]


def _choices(view: GroupView, ids: list[str]) -> str:
    shown = "、".join(f"{view.names[item]}（{item}）" for item in ids[:_LIMIT])
    return f"匹配到多位群友，请用 QQ 号指明：{shown}"


def _person(view: GroupView, text: str, sender_id: str) -> str:
    if not text:
        if sender_id not in view.names:
            raise _Reply("还没有提问者的成员记录，稍后再试。")
        return sender_id
    found = _matches(view, text)
    if not found:
        raise _Reply(f"本群没有找到“{text}”。")
    if len(found) > 1:
        raise _Reply(_choices(view, found))
    return found[0]


def _limit(value: int | None) -> str:
    return "不限" if value is None else f"{value} 次"


def _relation(item: dict[str, Any]) -> str:
    facts = [_SOURCES.get(item["source"], item["source"])]
    if item["protected"]:
        facts.append("受保护")
    if item["streak"] >= 2:
        facts.append(f"连续 {item['streak']} 天")
    if item["mutual"]:
        facts.append("互相娶到")
    return f"{item['name']}（{'，'.join(facts)}）"


def _status(
    query: BondsQuery, view: GroupView, sender_id: str, arguments: dict[str, str]
) -> str:
    user_id = _person(view, arguments["target"], sender_id)
    status = query.member_status(view, user_id)
    if status is None:
        return "今天还没有数据。"
    lines = [f"{view.names[user_id]} 今天："]
    for item in status["modes"]:
        held = "、".join(map(_relation, item["relationships"])) or "无"
        facts = [f"现在{item['draw_block'] or '可以抽'}"]
        if item["designated_limit"]:
            facts.append(f"指定剩 {item['designated_remaining']} 次")
        if item["steal_enabled"]:
            wait = (
                f"，冷却 {item['steal_ready_in']} 秒" if item["steal_ready_in"] else ""
            )
            facts.append(f"抢夺剩 {_limit(item['steal_remaining'])}{wait}")
        if item["force_limit"]:
            facts.append(f"强娶剩 {item['force_remaining']} 次")
        if item["divorce_enabled"]:
            facts.append(f"离婚剩 {_limit(item['divorce_remaining'])}")
        lines.append(f"{MODE_NAMES[item['mode']]}：{held}；{'，'.join(facts)}")
    if status["invites_sent"] or status["invites_received"]:
        lines.append(
            f"待确认赠送：发出 {status['invites_sent']}，收到 {status['invites_received']}"
        )
    lines.append(f"重置：{status['reset_at']}")
    return "\n".join(lines)


def _characters(query: BondsQuery, view: GroupView, text: str) -> list[Candidate]:
    return rules.match_candidates(query.status.character_candidates(view.config), text)


def _lookup(
    query: BondsQuery, view: GroupView, sender_id: str, arguments: dict[str, str]
) -> str:
    text = arguments["target"]
    if text:
        people = _matches(view, text)
        found = [(key, view.names[key]) for key in people] or [
            (item.subject_id, item.name) for item in _characters(query, view, text)
        ]
        if not found:
            raise _Reply(f"本群没有找到叫“{text}”的群友或角色。")
        if len(people) > 1:
            raise _Reply(_choices(view, people))
        if len(found) > 1:
            names = "、".join(name for _key, name in found[:_LIMIT])
            raise _Reply(f"匹配到多个角色，请写全名：{names}")
        key, name = found[0]
    else:
        key = _person(view, "", sender_id)
        name = view.names[key]
    holders = query.holders(view, key)
    if not holders:
        return f"今天还没有人得到{name}。"
    return f"今天得到{name}的人：" + "、".join(map(_relation, holders))


def _pair(
    query: BondsQuery, view: GroupView, sender_id: str, arguments: dict[str, str]
) -> str:
    if not arguments["target"]:
        raise _Reply("pair 需要 target：另一位群友的 QQ 号或群名片。")
    second = _person(view, arguments["target"], sender_id)
    first = _person(view, arguments["target2"], sender_id)
    if first == second:
        raise _Reply("pair 需要两位不同的群友。")
    if sender_id not in {first, second}:
        if not view.config["llm_tool"]["others_intimacy"]:
            return "本群只允许查询提问者自己与别人的亲密度。"
    elif second == sender_id:
        first, second = second, first
    pair = query.statistics.pair_intimacy(view.scope_id, first, second)
    left, right = view.names[first], view.names[second]
    lines = [
        f"{left} 对 {right} 的亲密度：{pair['forward_score']}",
        f"{right} 对 {left} 的亲密度：{pair['reverse_score']}",
    ]
    for owner, subject in ((first, second), (second, first)):
        for item in query.holders(view, subject):
            if item["owner_id"] == owner:
                lines.append(
                    f"{view.names[owner]} 今天娶了 {_relation({**item, 'name': view.names[subject]})}"
                )
        failures = query.status.force_failures(
            scope_id=view.scope_id, actor_id=owner, target_id=subject
        )
        if failures:
            lines.append(
                f"{view.names[owner]} 强娶 {view.names[subject]} 已连续失败 {failures} 次"
            )
    return "\n".join(lines)


def _ranking(
    query: BondsQuery, view: GroupView, _sender_id: str, arguments: dict[str, str]
) -> str:
    kind = arguments["kind"] or "intimacy"
    if kind not in RANKINGS:
        raise _Reply(f"kind 只能是：{'、'.join(RANKINGS)}。")
    if kind == "intimacy":
        title = "亲密度排行"
        rows = [
            f"{row['source_name']} → {row['target_name']} {row['score']}"
            for row in query.intimacy_ranking(view, _LIMIT)
        ]
    elif kind == "activity":
        title = f"近 {view.config['statistics']['activity_window_days']} 天发言排行"
        rows = [
            f"{row['name']} {row['messages']} 条，活跃 {row['active_days']} 天"
            for row in query.activity_ranking(view, _LIMIT)
        ]
    elif kind == "steals":
        title = "抢夺成功次数"
        rows = [
            f"{row['name']} {row['times']} 次"
            for row in query.steal_ranking(view, _LIMIT)
        ]
    else:
        stats = query.status.group_stats(
            scope_id=view.scope_id,
            period_id=str(view.period["id"]) if view.period else "",
            since=0,
            limit=_LIMIT,
            hidden=view.hidden,
        )
        if kind == "draws":
            title = "抽取次数"
            rows = [
                f"{view.names[row['user_id']]} {row['times']} 次"
                for row in stats["drawers"]
                if row["user_id"] in view.names
            ]
        else:
            title = "被抽到最多的角色"
            rows = [f"{row['name']} {row['times']} 次" for row in stats["characters"]]
    if not rows:
        return f"{title}：没有数据或本群已关闭。"
    return f"{title}：\n" + "\n".join(
        f"{index}. {row}" for index, row in enumerate(rows, 1)
    )


def _recent(
    query: BondsQuery, view: GroupView, _sender_id: str, _arguments: dict[str, str]
) -> str:
    rows = query.recent(view, _LIMIT)
    if not rows:
        return "最近没有抢夺、强娶、赠送、离婚或指定。"
    zone = ZoneInfo(view.config["reset"]["timezone"])
    return "\n".join(
        f"{datetime.fromtimestamp(row['created_at'], zone):%m-%d %H:%M} {row['text']}"
        for row in rows
    )


def _catalog(
    query: BondsQuery, view: GroupView, _sender_id: str, arguments: dict[str, str]
) -> str:
    period_id = str(view.period["id"]) if view.period else ""
    pools = query.status.drawable_characters(
        scope_id=view.scope_id, period_id=period_id, config=view.config
    )
    text = arguments["target"]
    if not text:
        if not pools:
            return "本群没有启用角色池。"
        return "本群启用的角色池：" + "、".join(
            f"{pool['name']}（{MODE_NAMES[pool['mode']]}，{len(pool['characters'])} 个角色）"
            for pool in pools
        )
    for pool in pools:
        if text.casefold() in {pool["id"].casefold(), pool["name"].casefold()}:
            names = [item["name"] for item in pool["characters"] if not item["problem"]]
            more = f"等 {len(names)} 个" if len(names) > 80 else ""
            return f"{pool['name']}：{'、'.join(names[:80])}{more}"
    found = _characters(query, view, text)
    if not found:
        raise _Reply(f"本群没有叫“{text}”的角色或角色池。")
    if len(found) > 1:
        names = "、".join(item.name for item in found[:_LIMIT])
        raise _Reply(f"匹配到多个角色，请写全名：{names}")
    info = query.status.character_info(
        scope_id=view.scope_id, period_id=period_id, character_id=found[0].subject_id
    )
    holders = "、".join(
        view.names.get(item["owner_id"], "群友") for item in info["holders"]
    )
    return "\n".join(
        [
            f"角色：{info['name']}",
            f"别名：{'、'.join(info['aliases']) or '无'}",
            f"所在角色池：{'、'.join(info['pools']) or '无'}",
            f"今天的持有者：{holders or '无'}",
            f"本群累计得到 {info['times']} 次，{info['collectors']} 人收集过",
        ]
    )


def _collection(
    query: BondsQuery, view: GroupView, sender_id: str, arguments: dict[str, str]
) -> str:
    user_id = _person(view, arguments["target"], sender_id)
    modes = tuple(mode for mode in ("wife", "husband") if view.mode_enabled(mode))
    if not modes:
        return "本群没有开启老婆或老公玩法。"
    lines = [f"{view.names[user_id]} 的图鉴："]
    for item in query.status.collection(
        scope_id=view.scope_id, user_id=user_id, config=view.config, modes=modes
    ):
        top = "、".join(f"{row['name']}×{row['times']}" for row in item["entries"][:5])
        lines.append(
            f"{MODE_NAMES[item['mode']]}：{item['collected']}/{item['total']}"
            + (f"，最多的是 {top}" if top else "")
        )
    return "\n".join(lines)


def _rules(
    _query: BondsQuery, view: GroupView, _sender_id: str, _arguments: dict[str, str]
) -> str:
    keywords = view.config["commands"]["keywords"]
    commands = {
        "wife": ("draw_wife", "steal_wife", "gift_wife", "divorce_wife"),
        "husband": ("draw_husband", "steal_husband", "gift_husband", "divorce_husband"),
        "member": ("draw_member", "steal_member", "force_member", "divorce_member"),
    }
    lines = [
        f"{MODE_NAMES[mode]}（指令：{'、'.join(keywords[action][0] for action in actions)}）："
        + "；".join(mode_rules(view.config, {"mode": mode}))
        for mode, actions in commands.items()
        if view.mode_enabled(mode)
    ]
    if not lines:
        return "本群没有开启任何玩法。"
    lines.append(
        f"次数每天 {view.config['reset']['time']} 重置；抢来、强娶和指定的关系当天受保护。全部指令发送“{keywords['help'][0]}”查看。"
    )
    return "\n".join(lines)


_HANDLERS = {
    "status": _status,
    "lookup": _lookup,
    "pair": _pair,
    "ranking": _ranking,
    "recent": _recent,
    "catalog": _catalog,
    "collection": _collection,
    "rules": _rules,
}
