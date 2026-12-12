"""玩家的个人设置：是否参与娶群友、是否允许被强娶、是否出现在排行里。

与管理员名单互不影响。退出后立即不再被抽到、强娶、抢走或转送；当天已有的关系保留到
重置，相关的待确认赠送作废，历史、图鉴与亲密度都不删除。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from sqlite3 import Row

from .gameplay_base import GameplayBase


@dataclass(frozen=True, slots=True)
class Preference:
    join_member: bool = True
    allow_force: bool = True
    show_rank: bool = True


DEFAULT = Preference()
# 字段 →（群里使用的名称, 开启时的含义, 关闭时的含义）。
OPTIONS: dict[str, tuple[str, str, str]] = {
    "join_member": (
        "娶群友",
        "参与娶群友，别人可能抽到你",
        "不参与娶群友，别人抽不到你，你也不能用这个玩法",
    ),
    "allow_force": (
        "被强娶",
        "别人可以强娶你",
        "别人不能强娶你，你也不能强娶别人",
    ),
    "show_rank": (
        "上榜",
        "出现在本群的排行与统计里",
        "不出现在本群的排行与统计里",
    ),
}


class PreferenceService(GameplayBase):
    def load(self, scope_id: int) -> dict[str, Preference]:
        """本群改过设置的人；不在结果里的人全部开启。"""

        with self.storage.read() as db:
            rows = db.execute(
                "SELECT * FROM member_preferences WHERE scope_id=?", (scope_id,)
            ).fetchall()
        return {str(row["user_id"]): _preference(row) for row in rows}

    def set(
        self, *, scope_id: int, user_id: str, option: str, value: bool, now: int
    ) -> Preference:
        """修改一项并返回最新设置；退出娶群友时作废与本人有关的待确认赠送。"""

        with self.storage.transaction() as db:
            row = db.execute(
                "SELECT * FROM member_preferences WHERE scope_id=? AND user_id=?",
                (scope_id, user_id),
            ).fetchone()
            changed = replace(_preference(row) if row else DEFAULT, **{option: value})
            if changed == DEFAULT:
                db.execute(
                    "DELETE FROM member_preferences WHERE scope_id=? AND user_id=?",
                    (scope_id, user_id),
                )
            else:
                db.execute(
                    """INSERT INTO member_preferences(scope_id,user_id,join_member,allow_force,show_rank,updated_at)
                       VALUES(?,?,?,?,?,?) ON CONFLICT(scope_id,user_id) DO UPDATE SET
                       join_member=excluded.join_member,allow_force=excluded.allow_force,
                       show_rank=excluded.show_rank,updated_at=excluded.updated_at""",
                    (
                        scope_id,
                        user_id,
                        changed.join_member,
                        changed.allow_force,
                        changed.show_rank,
                        now,
                    ),
                )
            if option == "join_member" and not value:
                for invite in db.execute(
                    """SELECT DISTINCT i.relationship_id FROM gift_invites i
                       JOIN relationships r ON r.id=i.relationship_id
                       WHERE i.scope_id=? AND i.state='pending' AND i.mode='member'
                         AND ? IN (i.sender_id,i.recipient_id,r.subject_id)""",
                    (scope_id, user_id),
                ).fetchall():
                    self._invalidate_relation_invites(
                        db, invite["relationship_id"], now, "participant_opted_out"
                    )
        return changed


def _preference(row: Row) -> Preference:
    return Preference(
        bool(row["join_member"]), bool(row["allow_force"]), bool(row["show_rank"])
    )
