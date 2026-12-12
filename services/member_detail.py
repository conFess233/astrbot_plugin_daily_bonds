"""管理页的成员详情：今日关系与计数、最近操作、亲密度与活跃度，供核对和纠错。"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from .game_status import StatusService
from .operation_text import describe_operations, member_names
from .preferences import OPTIONS, PreferenceService
from .storage import SQLiteStorage

_COUNTERS = (
    "normal_draws",
    "designated_draws",
    "steal_attempts",
    "force_attempts",
    "stolen_successes",
    "divorces",
)
_RECENT = 20
_ACTIVITY_DAYS = 30


class MemberDetailService:
    def __init__(self, storage: SQLiteStorage) -> None:
        self.storage = storage
        self.status = StatusService(storage)
        self.preferences = PreferenceService(storage)

    def detail(self, scope_id: int, user_id: str, now: int) -> dict[str, Any]:
        config, _revision = self.storage.get_settings(scope_id)
        chosen = self.preferences.load(scope_id).get(user_id)
        zone = ZoneInfo(config["reset"]["timezone"])
        with self.storage.read() as db:
            member = db.execute(
                "SELECT card,nickname,is_present,is_known_bot,last_observed_at FROM members WHERE scope_id=? AND user_id=?",
                (scope_id, user_id),
            ).fetchone()
            period = db.execute(
                "SELECT * FROM periods WHERE scope_id=? AND state='current'",
                (scope_id,),
            ).fetchone()
            operations = describe_operations(
                db,
                scope_id,
                db.execute(
                    """SELECT * FROM operation_log WHERE scope_id=? AND actor_id=? AND actor_type='qq'
                       ORDER BY created_at DESC,id DESC LIMIT ?""",
                    (scope_id, user_id, _RECENT),
                ).fetchall(),
            )
            corrections = describe_operations(
                db,
                scope_id,
                db.execute(
                    """SELECT * FROM operation_log WHERE scope_id=:scope AND actor_type='dashboard'
                       AND (json_extract(data_json,'$.spec.user_id')=:user
                            OR json_extract(data_json,'$.spec.source_id')=:user
                            OR json_extract(data_json,'$.spec.target_id')=:user
                            OR json_extract(data_json,'$.before.owner_id')=:user)
                       ORDER BY created_at DESC,id DESC LIMIT :limit""",
                    {"scope": scope_id, "user": user_id, "limit": _RECENT},
                ).fetchall(),
            )
            edges = db.execute(
                """SELECT source_id,target_id,score,updated_at FROM intimacy_edges
                   WHERE scope_id=? AND (source_id=? OR target_id=?) ORDER BY score DESC""",
                (scope_id, user_id, user_id),
            ).fetchall()
            days = _by_day(
                db.execute(
                    """SELECT observed_second,message_count FROM activity_seconds
                       WHERE scope_id=? AND user_id=? AND observed_second>=? AND message_count>0""",
                    (scope_id, user_id, now - _ACTIVITY_DAYS * 86400),
                ),
                zone,
            )
            counters = {
                str(row["mode"]): {key: int(row[key]) for key in _COUNTERS}
                for row in (
                    db.execute(
                        "SELECT * FROM daily_counters WHERE scope_id=? AND period_id=? AND user_id=?",
                        (scope_id, period["id"], user_id),
                    )
                    if period is not None
                    else ()
                )
            }
            if member is None and not (operations or corrections or edges or days):
                raise ValueError(
                    f"本群没有 QQ 号为 {user_id} 的成员，也没有这个人的历史记录，请核对号码。"
                )
            names = member_names(
                db,
                scope_id,
                {str(row[key]) for row in edges for key in ("source_id", "target_id")},
            )
        today = None
        if period is not None:
            today = self._today(scope_id, dict(period), user_id, config, now)
            for item in today["modes"]:
                item["used"] = counters.get(item["mode"], dict.fromkeys(_COUNTERS, 0))
        return {
            "user_id": user_id,
            "name": str(member["card"] or member["nickname"] or user_id)
            if member
            else user_id,
            "membership": "unknown"
            if member is None
            else "present"
            if member["is_present"]
            else "left",
            # 本人用“姻缘设置”关闭的项目。
            "closed_options": [
                label
                for key, (label, _on, _off) in OPTIONS.items()
                if chosen is not None and not getattr(chosen, key)
            ],
            "bot": bool(member and member["is_known_bot"]),
            "period": {key: period[key] for key in ("starts_at", "ends_at", "timezone")}
            if period
            else None,
            "today": today,
            "operations": operations,
            "corrections": corrections,
            "intimacy": _pairs(edges, user_id, names),
            "activity": {
                "enabled": bool(config["statistics"]["activity_enabled"]),
                "window_days": int(config["statistics"]["activity_window_days"]),
                "days": [
                    {"date": key, "messages": days[key]}
                    for key in sorted(days, reverse=True)
                ],
            },
        }

    def _today(
        self,
        scope_id: int,
        period: dict[str, Any],
        user_id: str,
        config: dict[str, Any],
        now: int,
    ) -> dict[str, Any]:
        with self.storage.read() as db:
            related = {
                str(row[0])
                for row in db.execute(
                    """SELECT subject_id FROM relationships WHERE scope_id=? AND period_id=? AND owner_id=? AND subject_kind='member'
                       UNION SELECT source_owner_id FROM relationships
                       WHERE scope_id=? AND period_id=? AND owner_id=? AND source_owner_id IS NOT NULL""",
                    (scope_id, period["id"], user_id) * 2,
                )
            }
            names = member_names(db, scope_id, related)
        result = self.status.collect(
            scope_id=scope_id,
            period=period,
            user_id=user_id,
            config=config,
            member_names=names,
            now=now,
        )
        for item in result["modes"]:
            for relation in item["relationships"]:
                owner = relation["source_owner_id"]
                relation["source_owner_name"] = names.get(owner, owner)
        return result

    def activity_day(self, scope_id: int, user_id: str, date: str) -> dict[str, Any]:
        """某人某天的逐秒发言记录，供修正活跃度时选中原始时间点。"""

        config, _revision = self.storage.get_settings(scope_id)
        zone = ZoneInfo(config["reset"]["timezone"])
        try:
            day = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=zone)
        except ValueError as exc:
            raise ValueError("日期格式应为 YYYY-MM-DD。") from exc
        start, end = int(day.timestamp()), int((day + timedelta(days=1)).timestamp())
        with self.storage.read() as db:
            rows = db.execute(
                """SELECT observed_second,message_count FROM activity_seconds
                   WHERE scope_id=? AND user_id=? AND observed_second>=? AND observed_second<? AND message_count>0
                   ORDER BY observed_second DESC""",
                (scope_id, user_id, start, end),
            ).fetchall()
        return {
            "date": date,
            "records": [
                {
                    "observed_second": int(row["observed_second"]),
                    "time": datetime.fromtimestamp(
                        int(row["observed_second"]), zone
                    ).strftime("%H:%M:%S"),
                    "message_count": int(row["message_count"]),
                }
                for row in rows
            ],
        }


def _by_day(rows: Iterable[Any], zone: ZoneInfo) -> Counter[str]:
    days: Counter[str] = Counter()
    for second, amount in rows:
        days[datetime.fromtimestamp(int(second), zone).date().isoformat()] += int(
            amount
        )
    return days


def _pairs(
    edges: Iterable[Any], user_id: str, names: dict[str, str]
) -> list[dict[str, Any]]:
    """每位相关成员一行，同时给出双向分数；按两个方向的总分排序。"""

    pairs: dict[str, dict[str, Any]] = {}
    for row in edges:
        outgoing = str(row["source_id"]) == user_id
        other = str(row["target_id"] if outgoing else row["source_id"])
        item = pairs.setdefault(
            other,
            {"user_id": other, "name": names.get(other, other), "given": 0, "got": 0},
        )
        item["given" if outgoing else "got"] = int(row["score"])
    return sorted(
        pairs.values(), key=lambda item: (-item["given"] - item["got"], item["user_id"])
    )
