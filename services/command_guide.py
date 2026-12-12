"""“姻缘规则”“角色列表”与“姻缘设置”：告诉玩家本群怎么玩、能抽什么、自己为什么不能抽。"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from typing import Any

from .command_features import FeatureHandler
from .command_replies import RuntimeReply
from .game_status import StatusService
from .message_templates import MESSAGE_CONTEXT, render_message
from .preferences import DEFAULT, OPTIONS, PreferenceService

PAGE_SIZE = 60
MODE_NAMES = {"wife": "老婆", "husband": "老公", "member": "群友"}


class GuideHandler:
    def __init__(
        self,
        status: StatusService,
        preferences: PreferenceService,
        features: FeatureHandler,
    ) -> None:
        self.status = status
        self.preferences = preferences
        self.features = features

    async def group_rules(self, values: Mapping[str, Any]) -> str | RuntimeReply:
        config = values["config"]
        current = await asyncio.to_thread(
            self.status.collect,
            scope_id=values["scope_id"],
            period=values["period"],
            user_id=values["actor_id"],
            config=config,
            member_names={},
            now=values["now"],
        )
        groups = [
            {"label": MODE_NAMES[item["mode"]], "commands": mode_rules(config, item)}
            for item in current["modes"]
            if item["enabled"]
        ]
        groups.append(
            {
                "label": "你现在",
                "commands": [
                    f"{MODE_NAMES[item['mode']]}：{item['draw_block'] or '可以抽'}"
                    for item in current["modes"]
                    if item["enabled"]
                ]
                or ["本群没有开启任何玩法"],
            }
        )
        keywords = config["commands"]["keywords"]
        notes = [
            f"次数在每天 {config['reset']['time']} 重置，下次是{current['reset_at']}。",
            "抢来、强娶或指定得到的关系当天受保护，不能被抢夺、赠送或离婚；别人仍可用强娶争夺群友。",
            f"发送“{keywords['help'][0]}”查看全部指令，“{keywords['my_settings'][0]}”调整自己的设置。",
        ]
        title = render_message(
            config,
            "titles",
            "group_rules",
            group_name=values.get("group_name") or "本群",
        )
        lines = [
            title,
            *(
                f"【{group['label']}】" + "；".join(group["commands"])
                for group in groups
            ),
            *notes,
        ]
        return await self.features.feature_reply(
            config,
            "group_rules",
            "help",
            "help.html",
            lines,
            {"title": title, "groups": groups, "notes": notes},
        )

    async def character_list(self, values: Mapping[str, Any]) -> str | RuntimeReply:
        config, command = values["config"], values["command"]
        pools = await asyncio.to_thread(
            self.status.drawable_characters,
            scope_id=values["scope_id"],
            period_id=values["period_id"],
            config=config,
        )
        wanted = (command.argument or "").casefold()
        if wanted:
            pools = [
                pool
                for pool in pools
                if wanted
                in {
                    MODE_NAMES[pool["mode"]],
                    pool["id"].casefold(),
                    pool["name"].casefold(),
                }
            ]
            if not pools:
                return render_message(
                    config, "errors", "character_missing", name=command.argument
                )
        if not pools:
            return render_message(config, "errors", "mode_closed")
        names = MESSAGE_CONTEXT.get().get("member_names", {})
        rows = [(pool, item) for pool in pools for item in pool["characters"]]
        pages = max(1, -(-len(rows) // PAGE_SIZE))
        page = command.page or 1
        if page > pages:
            return render_message(config, "errors", "page_out_of_range", pages=pages)
        title = render_message(config, "titles", "character_list")
        groups: dict[str, dict[str, Any]] = {}
        for pool, item in rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]:
            free = sum(
                not (row["owner_id"] or row["problem"]) for row in pool["characters"]
            )
            group = groups.setdefault(
                pool["id"],
                {
                    "label": f"{pool['name']}（{MODE_NAMES[pool['mode']]}）",
                    "count": f"共 {len(pool['characters'])} 个，现在能抽到 {free} 个",
                    "entries": [],
                },
            )
            note = item["problem"] or (
                f"{names.get(item['owner_id'], '群友')} 持有"
                if item["owner_id"]
                else ""
            )
            group["entries"].append({"name": item["name"], "note": note})
        shown = list(groups.values())
        keyword = config["commands"]["keywords"]["character_list"][0]
        more = (
            f"第 {page}/{pages} 页，发送“{keyword}{f' {command.argument}' if command.argument else ''} 页码”翻页"
            if pages > 1
            else ""
        )
        lines = [title]
        for group in shown:
            lines.append(f"【{group['label']}】{group['count']}")
            lines.append(
                "、".join(
                    entry["name"] + (f"（{entry['note']}）" if entry["note"] else "")
                    for entry in group["entries"]
                )
            )
        if not rows:
            lines.append("角色池里还没有角色。")
        if more:
            lines.append(more)
        return await self.features.feature_reply(
            config,
            "character_list",
            "collection",
            "characters.html",
            lines,
            {
                "title": title,
                "subtitle": more or f"共 {len(rows)} 个角色",
                "groups": shown,
            },
        )

    async def my_settings(self, values: Mapping[str, Any]) -> str | RuntimeReply:
        config, argument = values["config"], values["command"].argument
        current = values["preferences"].get(values["actor_id"], DEFAULT)
        keyword = config["commands"]["keywords"]["my_settings"][0]
        notes = [
            f"修改：{keyword} <{'|'.join(item[0] for item in OPTIONS.values())}> <开|关>"
        ]
        if argument:
            option, _, state = argument.partition(":")
            current = await asyncio.to_thread(
                self.preferences.set,
                scope_id=values["scope_id"],
                user_id=values["actor_id"],
                option=option,
                value=state == "on",
                now=values["now"],
            )
            if option == "join_member" and state == "off":
                notes.insert(0, "今天已有的群友关系保留到重置，历史与亲密度不删除。")
        rows = [
            f"{label}：{'开' if getattr(current, key) else '关'}（{on if getattr(current, key) else off}）"
            for key, (label, on, off) in OPTIONS.items()
        ]
        names = MESSAGE_CONTEXT.get().get("member_names", {})
        title = render_message(
            config, "titles", "my_settings", name=names.get(values["actor_id"], "群友")
        )
        return await self.features.feature_reply(
            config,
            "my_settings",
            "status",
            "help.html",
            [title, *rows, *notes],
            {
                "title": title,
                "groups": [{"label": "只对本群生效", "commands": rows}],
                "notes": notes,
            },
        )


def mode_rules(config: Mapping[str, Any], item: Mapping[str, Any]) -> list[str]:
    """一种玩法的次数与成功率，每项一句。"""

    mode = item["mode"]
    settings = config["modes"][mode]

    def times(limit: int) -> str:
        return f"每天 {limit} 次" if limit else "不限次数"

    result = [
        f"每天抽 {settings['capacity']} 次，最多同时持有 {settings['capacity']} 位"
    ]
    if settings.get("designated_limit"):
        result.append(f"可以指定角色，{times(settings['designated_limit'])}")
    if settings["steal_enabled"]:
        result.append(
            f"抢夺{times(settings['steal_attempt_limit'])}，成功率 {settings['steal_probability'] * 100:g}%"
            + (" 起" if settings["steal_intimacy_bonus"] else "")
        )
    if settings.get("force_limit"):
        bonus = settings["force_intimacy_bonus"] or settings["force_pity_step"]
        result.append(
            f"强娶{times(settings['force_limit'])}，成功率 {settings['force_probability'] * 100:g}%"
            + (" 起" if bonus else "")
        )
    if settings["gift_enabled"]:
        result.append(
            "可以赠送"
            + ("，对方确认后生效" if settings["gift_mode"] == "confirm" else "")
        )
    if settings["divorce_enabled"]:
        result.append(f"离婚{times(settings['divorce_limit'])}")
    return result
