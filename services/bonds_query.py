"""本群姻缘数据的只读查询，供其他插件（插件服务）与聊天模型（查询工具）共用。

不创建群记录或周期、不消耗次数；群未启用、玩法关闭或用户被排除时一律没有结果。
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from ..models.scope import Scope
from .access import AccessService
from .game_status import MODES, StatusService
from .operation_text import describe_operations
from .preferences import PreferenceService
from .statistics import StatisticsService
from .storage import SQLiteStorage

_PUBLIC_KINDS = (
    "steal",
    "force",
    "gift",
    "gift_accept",
    "divorce",
    "draw_designated",
)


@dataclass(frozen=True, slots=True)
class GroupView:
    """一个已启用的群在查询时刻的状态；``period`` 为空表示当前没有有效周期。"""

    scope_id: int
    config: Mapping[str, Any]
    now: int
    period: dict[str, Any] | None
    names: dict[str, str] = field(default_factory=dict)
    # 选择不上榜的人。
    hidden: frozenset[str] = frozenset()

    @property
    def listed(self) -> set[str]:
        return set(self.names) - self.hidden

    def mode_enabled(self, mode: str) -> bool:
        return bool(self.config["modes"][mode]["enabled"])


class BondsQuery:
    def __init__(self, storage: SQLiteStorage) -> None:
        self.storage = storage
        self.access = AccessService()
        self.status = StatusService(storage)
        self.statistics = StatisticsService(storage)
        self.preferences = PreferenceService(storage)

    def open(
        self, platform_id: str, self_id: str, group_id: str, now: int
    ) -> GroupView | None:
        """群没有记录、未获准入或已停用时返回 None。"""

        scope = Scope(str(platform_id), str(self_id), str(group_id))
        scope_id = self.storage.get_scope_id(scope)
        if scope_id is None:
            return None
        if not self.access.group_allowed(self.storage.get_settings()[0], scope):
            return None
        config, _revision = self.storage.get_settings(scope_id)
        if not config["enabled"]:
            return None
        hidden = frozenset(
            user_id
            for user_id, item in self.preferences.load(scope_id).items()
            if not item.show_rank
        )
        with self.storage.read() as db:
            period = db.execute(
                "SELECT * FROM periods WHERE scope_id=? AND state='current' AND ends_at>?",
                (scope_id, now),
            ).fetchone()
            members = db.execute(
                "SELECT user_id,card,nickname FROM members WHERE scope_id=? AND is_present=1 AND is_known_bot=0",
                (scope_id,),
            ).fetchall()
        names = {
            str(row["user_id"]): str(row["card"] or row["nickname"] or row["user_id"])
            for row in members
            if self.access.user_allowed(config, str(row["user_id"]))
        }
        return GroupView(
            scope_id, config, now, dict(period) if period else None, names, hidden
        )

    def member_status(self, view: GroupView, user_id: str) -> dict[str, Any] | None:
        """某人本周期的关系与剩余次数；``modes`` 只含开启的玩法。"""

        if view.period is None or user_id not in view.names:
            return None
        result = self.status.collect(
            scope_id=view.scope_id,
            period=view.period,
            user_id=user_id,
            config=view.config,
            member_names=view.names,
            now=view.now,
        )
        return {
            **result,
            "modes": [item for item in result["modes"] if item["enabled"]],
        }

    def holders(self, view: GroupView, subject_id: str) -> list[dict[str, Any]]:
        """今天持有某个角色或群友的人，以及得到的方式。"""

        if view.period is None:
            return []
        with self.storage.read() as db:
            rows = db.execute(
                """SELECT DISTINCT owner_id,mode FROM relationships
                   WHERE scope_id=? AND period_id=? AND subject_id=? AND state='active'
                   ORDER BY acquired_at,id""",
                (view.scope_id, view.period["id"], subject_id),
            ).fetchall()
        result = []
        for row in rows:
            owner, mode = str(row["owner_id"]), str(row["mode"])
            status = self.member_status(view, owner)
            for item in status["modes"] if status else ():
                if item["mode"] != mode:
                    continue
                result += [
                    {**relation, "owner_id": owner, "name": view.names[owner]}
                    for relation in item["relationships"]
                    if relation["subject_id"] == subject_id
                ]
        return result

    def intimacy_ranking(self, view: GroupView, limit: int) -> list[dict[str, Any]]:
        if not view.config["display"]["intimacy_rank_enabled"]:
            return []
        rows = self.statistics.intimacy_rows(
            view.scope_id, eligible_user_ids=view.listed
        )
        return [
            {
                "source_id": row["source_id"],
                "source_name": view.names[row["source_id"]],
                "target_id": row["target_id"],
                "target_name": view.names[row["target_id"]],
                "score": int(row["score"]),
            }
            for row in rows[:limit]
        ]

    def activity_ranking(self, view: GroupView, limit: int) -> list[dict[str, Any]]:
        config = view.config
        if (
            not config["display"]["activity_rank_enabled"]
            or not config["statistics"]["activity_enabled"]
        ):
            return []
        rows = self.statistics.activity_rows(
            view.scope_id,
            now=view.now,
            window_days=config["statistics"]["activity_window_days"],
            timezone=config["reset"]["timezone"],
            eligible_user_ids=view.listed,
        )
        return [{**row, "name": view.names[row["user_id"]]} for row in rows[:limit]]

    def steal_ranking(self, view: GroupView, limit: int) -> list[dict[str, Any]]:
        with self.storage.read() as db:
            rows = db.execute(
                """SELECT actor_id,COUNT(*) AS times FROM operation_log
                   WHERE scope_id=? AND kind='steal' AND result_code='STOLEN'
                   GROUP BY actor_id ORDER BY times DESC,actor_id""",
                (view.scope_id,),
            ).fetchall()
        return [
            {"name": view.names[str(row["actor_id"])], "times": int(row["times"])}
            for row in rows
            if str(row["actor_id"]) in view.listed
        ][:limit]

    def recent(self, view: GroupView, limit: int) -> list[dict[str, Any]]:
        """最近的抢夺、强娶、赠送、离婚与指定，不含指令冷却等未执行的操作。"""

        modes = [mode for mode in MODES if view.mode_enabled(mode)]
        marks = ",".join("?" for _ in modes) or "NULL"
        kinds = ",".join("?" for _ in _PUBLIC_KINDS)
        with self.storage.read() as db:
            return describe_operations(
                db,
                view.scope_id,
                db.execute(
                    f"""SELECT * FROM operation_log WHERE scope_id=? AND actor_type='qq'
                        AND kind IN ({kinds}) AND mode IN ({marks})
                        ORDER BY created_at DESC,id DESC LIMIT ?""",
                    (view.scope_id, *_PUBLIC_KINDS, *modes, limit),
                ).fetchall(),
            )
