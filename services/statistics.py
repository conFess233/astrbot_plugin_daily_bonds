"""OneBot 原始消息与戳事件的幂等统计及群友抽取权重。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from collections.abc import Set as AbstractSet
from datetime import datetime, time, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

from astrbot.api import logger

from ..models.errors import StorageError
from .storage import SQLiteStorage


class StatisticsService:
    """统计有向亲密度和 UTC 秒级活跃度，二者分别幂等提交。"""

    def __init__(self, storage: SQLiteStorage) -> None:
        self.storage = storage

    def record_message(
        self,
        *,
        scope_id: int,
        raw_event: Mapping[str, Any],
        sender_id: str,
        mentioned_ids: Sequence[str],
        eligible_user_ids: set[str],
        bot_ids: set[str],
        intimacy_enabled: bool,
        activity_enabled: bool,
        active_points: int,
        passive_points: int,
        now: int,
        timezone: str = "Asia/Shanghai",
        replied_id: str | None = None,
        reply_active_points: int = 0,
        reply_passive_points: int = 0,
    ) -> bool:
        """记录一条真人群消息及本次 @ 与回复对象；重放不重复计分。

        同一人既被 @ 又被回复时只按 @ 计一次（QQ 回复常自动附带 @）。
        """

        if not sender_id or sender_id not in eligible_user_ids or sender_id in bot_ids:
            return False
        ZoneInfo(timezone)  # 保留 UTC 秒时间戳，查询时按生效时区计算自然日。

        def valid(user_id: str | None) -> bool:
            return bool(
                user_id
                and user_id != sender_id
                and user_id in eligible_user_ids
                and user_id not in bot_ids
            )

        points = {
            str(user_id): (active_points, passive_points)
            for user_id in mentioned_ids
            if valid(str(user_id))
        }
        if replied_id and valid(replied_id) and replied_id not in points:
            points[replied_id] = (reply_active_points, reply_passive_points)
        targets = tuple((user_id, *points[user_id]) for user_id in sorted(points))
        key, digest = _event_identity(raw_event, "message", now)
        return self._apply(
            scope_id=scope_id,
            event_key=key,
            payload_hash=digest,
            now=now,
            sender_id=sender_id,
            targets=targets,
            activity=activity_enabled,
            intimacy=intimacy_enabled,
        )

    def record_poke(
        self,
        *,
        scope_id: int,
        raw_event: Mapping[str, Any],
        source_id: str,
        target_id: str,
        eligible_user_ids: set[str],
        bot_ids: set[str],
        intimacy_enabled: bool,
        active_points: int,
        passive_points: int,
        now: int,
        activity_enabled: bool = True,
        timezone: str = "Asia/Shanghai",
    ) -> bool:
        """合格主动戳计活跃日；只有真人合格双方才记有向分值，不增加消息数。"""

        if (
            not source_id
            or not target_id
            or source_id == target_id
            or source_id not in eligible_user_ids
            or source_id in bot_ids
        ):
            return False
        intimacy = (
            intimacy_enabled
            and target_id in eligible_user_ids
            and target_id not in bot_ids
        )
        if not (activity_enabled or intimacy):
            return False
        ZoneInfo(timezone)
        key, digest = _event_identity(raw_event, "poke", now)
        return self._apply(
            scope_id=scope_id,
            event_key=key,
            payload_hash=digest,
            now=now,
            sender_id=source_id,
            targets=((target_id, active_points, passive_points),),
            activity=False,
            intimacy=intimacy,
            poke_activity=activity_enabled,
        )

    def pair_intimacy(
        self, scope_id: int, source_id: str, target_id: str
    ) -> dict[str, Any]:
        """读取两个累计有向分值；缺失的方向返回零，不合并为双向总分。"""
        with self.storage.read() as db:
            rows = db.execute(
                """SELECT source_id,target_id,score FROM intimacy_edges WHERE scope_id=?
                   AND ((source_id=? AND target_id=?) OR (source_id=? AND target_id=?))""",
                (scope_id, source_id, target_id, target_id, source_id),
            ).fetchall()
        scores = {
            (row["source_id"], row["target_id"]): int(row["score"]) for row in rows
        }
        return {
            "source_id": source_id,
            "target_id": target_id,
            "forward_score": scores.get((source_id, target_id), 0),
            "reverse_score": scores.get((target_id, source_id), 0),
        }

    def activity_rows(
        self,
        scope_id: int,
        *,
        now: int,
        window_days: int,
        timezone: str = "Asia/Shanghai",
        eligible_user_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """同一滚动窗口内的消息数与自然日活跃天数；主动戳只贡献活跃日。"""
        if not 1 <= window_days <= 365:
            raise ValueError("window_days 必须在 1 到 365 之间。")
        zone = ZoneInfo(timezone)
        start = now - window_days * 86400
        lower, upper = start + 1, now + 1
        first_day = datetime.fromtimestamp(start, zone).date()
        last_day = datetime.fromtimestamp(now, zone).date()
        boundaries = [
            int(
                datetime.combine(
                    first_day + timedelta(days=offset), time(), zone
                ).timestamp()
            )
            for offset in range((last_day - first_day).days + 2)
        ]
        totals: dict[str, int] = {}
        active_days: dict[str, int] = {}
        with self.storage.read() as db:
            if all(b - a == 86400 for a, b in pairwise(boundaries)):
                # 窗口内没有夏令时切换：自然日编号可直接由秒数算出，一次聚合完成。
                origin = boundaries[0]
                rows = db.execute(
                    """SELECT user_id,SUM(messages) AS messages,COUNT(DISTINCT day) AS days FROM (
                       SELECT user_id,message_count AS messages,(observed_second-?)/86400 AS day
                       FROM activity_seconds WHERE scope_id=? AND observed_second>=? AND observed_second<? AND message_count>0
                       UNION ALL SELECT user_id,0,(observed_second-?)/86400 FROM activity_pokes
                       WHERE scope_id=? AND observed_second>=? AND observed_second<?)
                       GROUP BY user_id""",
                    (origin, scope_id, lower, upper, origin, scope_id, lower, upper),
                ).fetchall()
                for row in rows:
                    user_id = str(row["user_id"])
                    totals[user_id] = int(row["messages"])
                    active_days[user_id] = int(row["days"])
            else:
                # 有夏令时切换的时区按自然日边界逐日聚合。
                for day_start, day_end in pairwise(boundaries):
                    rows = db.execute(
                        """SELECT user_id,SUM(messages) AS messages FROM (
                           SELECT user_id,message_count AS messages FROM activity_seconds
                           WHERE scope_id=? AND observed_second>=? AND observed_second<? AND message_count>0
                           UNION ALL SELECT user_id,0 FROM activity_pokes
                           WHERE scope_id=? AND observed_second>=? AND observed_second<?)
                           GROUP BY user_id""",
                        (
                            scope_id,
                            max(lower, day_start),
                            min(upper, day_end),
                        )
                        * 2,
                    ).fetchall()
                    for row in rows:
                        user_id = str(row["user_id"])
                        totals[user_id] = totals.get(user_id, 0) + int(row["messages"])
                        active_days[user_id] = active_days.get(user_id, 0) + 1
        if eligible_user_ids is not None:
            totals = {
                user_id: count
                for user_id, count in totals.items()
                if user_id in eligible_user_ids
            }
        return sorted(
            [
                {
                    "user_id": user_id,
                    "messages": count,
                    "active_days": active_days[user_id],
                }
                for user_id, count in totals.items()
            ],
            key=lambda item: (-item["messages"], item["user_id"]),
        )

    def intimacy_rows(
        self, scope_id: int, *, eligible_user_ids: set[str] | None = None
    ) -> list[dict[str, Any]]:
        """排行榜与抽取共用本群有效成员之间的亲密度记录，不限个人榜范围。"""
        with self.storage.read() as db:
            rows = db.execute(
                "SELECT source_id,target_id,score FROM intimacy_edges WHERE scope_id=? ORDER BY score DESC,source_id,target_id",
                (scope_id,),
            ).fetchall()
        return [
            dict(row)
            for row in rows
            if eligible_user_ids is None
            or (
                row["source_id"] in eligible_user_ids
                and row["target_id"] in eligible_user_ids
            )
        ]

    def force_rows(
        self, scope_id: int, *, eligible_user_ids: AbstractSet[str] | None = None
    ) -> list[dict[str, Any]]:
        """统计操作记录保留期内合格成员的被强娶总次数与成功次数。"""

        with self.storage.read() as db:
            rows = db.execute(
                """SELECT json_extract(data_json,'$.candidate.subject_id') AS user_id,
                          COUNT(*) AS times,
                          SUM(CASE WHEN result_code='FORCED' THEN 1 ELSE 0 END) AS successes
                   FROM operation_log
                   WHERE scope_id=? AND kind='force' AND result_code IN ('FORCED','FORCE_FAILED')
                     AND json_extract(data_json,'$.candidate.subject_id') IS NOT NULL
                   GROUP BY user_id
                   ORDER BY times DESC,successes DESC,user_id""",
                (scope_id,),
            ).fetchall()
        return [
            {
                "user_id": str(row["user_id"]),
                "times": int(row["times"]),
                "successes": int(row["successes"] or 0),
            }
            for row in rows
            if eligible_user_ids is None or str(row["user_id"]) in eligible_user_ids
        ]

    def _apply(
        self,
        *,
        scope_id: int,
        event_key: str,
        payload_hash: str,
        now: int,
        sender_id: str,
        targets: Sequence[tuple[str, int, int]],
        activity: bool,
        intimacy: bool,
        poke_activity: bool = False,
    ) -> bool:
        try:
            with self.storage.transaction() as db:
                prior = db.execute(
                    "SELECT payload_hash,stats_applied FROM processed_events WHERE scope_id=? AND event_key=?",
                    (scope_id, event_key),
                ).fetchone()
                if prior:
                    if prior["payload_hash"] != payload_hash:
                        # 统计不值得中断整条消息：记录后跳过，指令照常处理。
                        logger.warning(
                            "今日姻缘：统计事件键 %s 的载荷与已记录的不同，跳过计分。",
                            event_key,
                        )
                        return False
                    if prior["stats_applied"]:
                        return False
                else:
                    db.execute(
                        "INSERT INTO processed_events(scope_id,event_key,payload_hash,observed_at,stats_applied) VALUES(?,?,?,?,1)",
                        (scope_id, event_key, payload_hash, now),
                    )
                if activity:
                    db.execute(
                        """INSERT INTO activity_seconds(scope_id,user_id,observed_second,message_count) VALUES(?,?,?,1)
                           ON CONFLICT(scope_id,user_id,observed_second) DO UPDATE SET message_count=message_count+1""",
                        (scope_id, sender_id, now),
                    )
                if poke_activity:
                    db.execute(
                        "INSERT OR IGNORE INTO activity_pokes(scope_id,user_id,observed_second) VALUES(?,?,?)",
                        (scope_id, sender_id, now),
                    )
                if intimacy:
                    for target_id, active_points, passive_points in targets:
                        _add_score(
                            db, scope_id, sender_id, target_id, active_points, now
                        )
                        _add_score(
                            db, scope_id, target_id, sender_id, passive_points, now
                        )
                if prior:
                    # 新事件插入时已标记为已统计；只有先由冷却等流程登记的事件需要补标。
                    db.execute(
                        "UPDATE processed_events SET stats_applied=1 WHERE scope_id=? AND event_key=?",
                        (scope_id, event_key),
                    )
            return True
        except sqlite3.Error as exc:
            raise StorageError(f"群聊统计事务失败：{exc}") from exc


def _add_score(
    db: sqlite3.Connection,
    scope_id: int,
    source_id: str,
    target_id: str,
    delta: int,
    now: int,
) -> None:
    if delta <= 0:
        return
    db.execute(
        """INSERT INTO intimacy_edges(scope_id,source_id,target_id,score,updated_at) VALUES(?,?,?,?,?)
           ON CONFLICT(scope_id,source_id,target_id) DO UPDATE SET score=score+excluded.score,updated_at=excluded.updated_at""",
        (scope_id, source_id, target_id, delta, now),
    )


def _event_identity(raw: Mapping[str, Any], prefix: str, now: int) -> tuple[str, str]:
    payload = json.dumps(
        raw, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    event_id = raw.get("message_id") or raw.get("notice_id") or raw.get("id")
    if event_id is None:
        source = json.dumps(
            [
                prefix,
                raw.get("post_type"),
                raw.get("notice_type"),
                raw.get("sub_type"),
                raw.get("user_id"),
                raw.get("target_id"),
                now,
                digest,
            ],
            ensure_ascii=False,
            separators=(",", ":"),
        )
        event_id = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return event_key_for(prefix, event_id, raw), digest


def event_key_for(prefix: str, event_id: Any, raw: Mapping[str, Any]) -> str:
    """事件键带上事件时间：OneBot 的 message_id 会循环复用，单靠 ID 会撞上旧消息。"""

    timestamp = raw.get("time")
    return (
        f"{prefix}:{event_id}:{timestamp}"
        if timestamp is not None
        else f"{prefix}:{event_id}"
    )
