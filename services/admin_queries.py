"""管理页的只读查询，按群限定范围。"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from ..models.scope import Scope
from .access import AccessService
from .operation_text import (
    RESULT_LABELS,
    describe_operations,
    member_names,
    result_label,
)
from .statistics import StatisticsService
from .storage import SQLiteStorage

# 历史筛选里的“类型”：把同一件事的几种记录归在一起。
_KIND_GROUPS = {
    "draw": ("draw", "draw_designated", "set_wife"),
    "gift": ("gift", "gift_accept", "gift_reject", "gift_cancel"),
    "admin": (
        "relationship_end",
        "intimacy_set",
        "activity_set",
        "counter_reset",
        "period_reset_relations",
        "period_reset_counters",
    ),
}


def _leaf_count(value: Any) -> int:
    if not isinstance(value, dict):
        return 1
    return sum(_leaf_count(item) for item in value.values())


class AdminQueryService:
    def __init__(self, storage: SQLiteStorage) -> None:
        self.storage = storage

    def dashboard(
        self, scope_id: int | None, *, days: int, timezone: str, now: int
    ) -> dict[str, Any]:
        """看板数据：操作次数来自操作记录，最长等于历史保留天数；角色热度为累计。"""

        zone = ZoneInfo(timezone)
        today = datetime.fromtimestamp(now, zone).date()
        dates = [today - timedelta(days=offset) for offset in range(days - 1, -1, -1)]
        since = int(
            datetime(
                dates[0].year, dates[0].month, dates[0].day, tzinfo=zone
            ).timestamp()
        )
        where = "" if scope_id is None else " AND scope_id=?"
        params = (since,) if scope_id is None else (since, scope_id)
        with self.storage.read() as db:
            results = db.execute(
                f"""SELECT result_code,COUNT(*) AS amount,COUNT(DISTINCT actor_id) AS actors
                    FROM operation_log WHERE created_at>=? AND actor_type='qq'{where}
                    GROUP BY result_code""",
                params,
            ).fetchall()
            actors = db.execute(
                f"SELECT COUNT(DISTINCT actor_id) FROM operation_log WHERE created_at>=? AND actor_type='qq'{where}",
                params,
            ).fetchone()[0]
            # 按小时聚合后再换算成本地日期，夏令时切换日也能正确归属。
            hours = db.execute(
                f"""SELECT created_at/3600 AS hour,COUNT(*) AS amount FROM operation_log
                    WHERE created_at>=? AND result_code IN ('DRAWN','DESIGNATED_DRAWN','FORCED'){where}
                    GROUP BY hour""",
                params,
            ).fetchall()
            collection_where = "" if scope_id is None else "WHERE e.scope_id=?"
            characters = db.execute(
                f"""SELECT COALESCE(c.name,e.character_id) AS name,SUM(e.times) AS times
                    FROM collection_entries e LEFT JOIN characters c ON c.id=e.character_id
                    {collection_where} GROUP BY e.character_id
                    ORDER BY times DESC,name LIMIT 10""",
                () if scope_id is None else (scope_id,),
            ).fetchall()
            groups = (
                db.execute(
                    """SELECT s.group_id,s.group_name,COUNT(*) AS amount FROM operation_log o
                       JOIN scopes s ON s.id=o.scope_id
                       WHERE o.created_at>=? AND o.actor_type='qq'
                       GROUP BY o.scope_id ORDER BY amount DESC,s.group_id LIMIT 10""",
                    (since,),
                ).fetchall()
                if scope_id is None
                else []
            )
        amounts = {str(row["result_code"]): int(row["amount"]) for row in results}
        by_date: Counter[str] = Counter()
        for row in hours:
            local = datetime.fromtimestamp(int(row["hour"]) * 3600, zone).date()
            by_date[local.isoformat()] += int(row["amount"])
        return {
            "days": days,
            "timezone": timezone,
            "totals": {
                "draws": sum(by_date.values()),
                "active_users": int(actors),
                "steal_success": amounts.get("STOLEN", 0),
                "steal_attempts": amounts.get("STOLEN", 0)
                + amounts.get("STEAL_FAILED", 0),
                "force_success": amounts.get("FORCED", 0),
                "force_attempts": amounts.get("FORCED", 0)
                + amounts.get("FORCE_FAILED", 0),
                "gifts": amounts.get("GIFTED", 0) + amounts.get("GIFT_ACCEPTED", 0),
                "divorces": amounts.get("DIVORCED", 0),
            },
            "trend": [
                {"date": item.isoformat(), "draws": by_date.get(item.isoformat(), 0)}
                for item in dates
            ],
            "characters": [
                {"name": str(row["name"]), "value": int(row["times"])}
                for row in characters
            ],
            "groups": [
                {
                    "name": row["group_name"] or f"群 {row['group_id']}",
                    "value": int(row["amount"]),
                }
                for row in groups
            ],
        }

    def relationships(
        self,
        scope_id: int,
        *,
        period_id: str | None,
        mode: str | None,
        query: str,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        where = ["r.scope_id=?"]
        args: list[Any] = [scope_id]
        if period_id:
            where.append("r.period_id=?")
            args.append(period_id)
        else:
            where.append("p.state='current'")
        if mode:
            if mode not in {"wife", "husband", "member"}:
                raise ValueError("mode 必须是 wife、husband 或 member。")
            where.append("r.mode=?")
            args.append(mode)
        term = query.strip()[:100]
        if term:
            where.append(
                """(r.owner_id LIKE ? OR r.subject_id LIKE ? OR ss.name LIKE ? OR r.owner_id IN
                   (SELECT user_id FROM members WHERE scope_id=? AND (card LIKE ? OR nickname LIKE ?)))"""
            )
            like = f"%{term}%"
            args.extend([like, like, like, scope_id, like, like])
        clause = " AND ".join(where)
        with self.storage.read() as db:
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM relationships r JOIN periods p ON p.id=r.period_id AND p.scope_id=r.scope_id JOIN subject_snapshots ss ON ss.id=r.snapshot_id WHERE {clause}",
                    args,
                ).fetchone()[0]
            )
            rows = db.execute(
                f"""SELECT r.id,r.period_id,r.mode,r.owner_id,r.subject_kind,r.subject_id,r.slot_kind,
                           CASE WHEN r.special_source='admin' THEN '管理员设置' WHEN r.special_source='force' THEN '强娶' WHEN r.slot_kind='steal' THEN '抢夺' WHEN r.slot_kind='designated' THEN '指定' ELSE '普通' END AS slot_label,
                           r.state,r.acquired_at,r.ended_at,
                           r.end_reason,r.version,ss.name AS snapshot_name,ss.source_revision,p.starts_at,p.ends_at,
                           COALESCE((SELECT GROUP_CONCAT(si.media_hash,char(31)) FROM snapshot_images si WHERE si.snapshot_id=ss.id),'') AS image_hashes
                    FROM relationships r JOIN periods p ON p.id=r.period_id AND p.scope_id=r.scope_id
                    JOIN subject_snapshots ss ON ss.id=r.snapshot_id WHERE {clause}
                    ORDER BY r.acquired_at DESC,r.id DESC LIMIT ? OFFSET ?""",
                (*args, limit, offset),
            ).fetchall()
            names = member_names(db, scope_id, {row["owner_id"] for row in rows})
        items = []
        for row in rows:
            item = dict(row)
            item["owner_name"] = names.get(row["owner_id"], row["owner_id"])
            item["image_hashes"] = (
                item["image_hashes"].split(chr(31)) if item["image_hashes"] else []
            )
            items.append(item)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def intimacy(
        self, scope_id: int, *, user_id: str | None, limit: int, offset: int
    ) -> dict[str, Any]:
        with self.storage.read() as db:
            if user_id:
                # 双方向都列出：ta 对别人的，以及别人对 ta 的。
                total = int(
                    db.execute(
                        "SELECT COUNT(*) FROM intimacy_edges WHERE scope_id=? AND (source_id=? OR target_id=?)",
                        (scope_id, user_id, user_id),
                    ).fetchone()[0]
                )
                rows = db.execute(
                    """SELECT source_id,target_id,score,updated_at FROM intimacy_edges
                       WHERE scope_id=? AND (source_id=? OR target_id=?)
                       ORDER BY source_id=? DESC,score DESC,target_id,source_id LIMIT ? OFFSET ?""",
                    (scope_id, user_id, user_id, user_id, limit, offset),
                ).fetchall()
            else:
                total = int(
                    db.execute(
                        "SELECT COUNT(*) FROM intimacy_edges WHERE scope_id=?",
                        (scope_id,),
                    ).fetchone()[0]
                )
                rows = db.execute(
                    "SELECT source_id,target_id,score,updated_at FROM intimacy_edges WHERE scope_id=? ORDER BY score DESC,source_id,target_id LIMIT ? OFFSET ?",
                    (scope_id, limit, offset),
                ).fetchall()
            names = member_names(
                db,
                scope_id,
                {row[key] for row in rows for key in ("source_id", "target_id")},
            )
        items = [
            {
                **dict(row),
                "source_name": names.get(row["source_id"], row["source_id"]),
                "target_name": names.get(row["target_id"], row["target_id"]),
            }
            for row in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def activity(
        self,
        scope_id: int,
        *,
        user_id: str | None,
        window_days: int,
        now: int,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        if not 1 <= window_days <= 365:
            raise ValueError("window_days 必须在 1 到 365 之间。")
        start = now - window_days * 86400
        config, _revision = self.storage.get_settings(scope_id)
        ranked = StatisticsService(self.storage).activity_rows(
            scope_id,
            now=now,
            window_days=window_days,
            timezone=config["reset"]["timezone"],
        )
        if user_id:
            ranked = [row for row in ranked if row["user_id"] == user_id]
        with self.storage.read() as db:
            args: list[Any] = [scope_id, start, now]
            user_clause = ""
            if user_id:
                user_clause = " AND user_id=?"
                args.append(user_id)
            rows = db.execute(
                f"""SELECT user_id,MIN(observed_second) AS first_observed,MAX(observed_second) AS last_observed
                    FROM activity_seconds WHERE scope_id=? AND observed_second>? AND observed_second<=? AND message_count>0{user_clause}
                    GROUP BY user_id""",
                args,
            ).fetchall()
            coverage = db.execute(
                f"SELECT MIN(observed_second),MAX(observed_second),SUM(message_count) FROM activity_seconds WHERE scope_id=? AND observed_second>? AND observed_second<=? AND message_count>0{user_clause}",
                args,
            ).fetchone()
            names = member_names(db, scope_id, {row["user_id"] for row in ranked})
        bounds = {row["user_id"]: row for row in rows}
        items = []
        for row in ranked[offset : offset + limit]:
            observed = bounds.get(row["user_id"])
            items.append(
                {
                    **row,
                    "name": names.get(row["user_id"], row["user_id"]),
                    "first_observed": observed["first_observed"] if observed else None,
                    "last_observed": observed["last_observed"] if observed else None,
                }
            )
        return {
            "items": items,
            "total": len(ranked),
            "limit": limit,
            "offset": offset,
            "window_days": window_days,
            "window_start": start,
            "window_end": now,
            "coverage": {
                "first_observed": coverage[0],
                "last_observed": coverage[1],
                "messages": int(coverage[2] or 0),
            },
        }

    def invites(
        self, scope_id: int, *, state: str | None, limit: int, offset: int
    ) -> dict[str, Any]:
        where = ["i.scope_id=?"]
        args: list[Any] = [scope_id]
        if state:
            allowed = {
                "pending",
                "accepted",
                "rejected",
                "cancelled",
                "expired",
                "invalidated",
            }
            if state not in allowed:
                raise ValueError("邀请状态无效。")
            where.append("i.state=?")
            args.append(state)
        clause = " AND ".join(where)
        with self.storage.read() as db:
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM gift_invites i WHERE {clause}", args
                ).fetchone()[0]
            )
            rows = db.execute(
                f"""SELECT i.id,i.period_id,i.mode,i.relationship_id,i.sender_id,i.recipient_id,i.state,i.created_at,i.expires_at,
                           i.finalized_at,i.reason,i.result_relationship_id,i.relationship_version,ss.name AS snapshot_name
                    FROM gift_invites i JOIN relationships r ON r.id=i.relationship_id JOIN subject_snapshots ss ON ss.id=r.snapshot_id
                    WHERE {clause} ORDER BY i.created_at DESC,i.id DESC LIMIT ? OFFSET ?""",
                (*args, limit, offset),
            ).fetchall()
            names = member_names(
                db,
                scope_id,
                {row[key] for row in rows for key in ("sender_id", "recipient_id")},
            )
        items = [
            {
                **dict(row),
                "sender_name": names.get(row["sender_id"], row["sender_id"]),
                "recipient_name": names.get(row["recipient_id"], row["recipient_id"]),
            }
            for row in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def scopes(
        self, *, query: str, limit: int, offset: int, scope_id: int | None = None
    ) -> dict[str, Any]:
        """群列表：按群名、群号或机器人号搜索，附准入结果与单独设置的项数。"""

        where: list[str] = ["s.merged_into IS NULL"]
        args: list[Any] = []
        term = query.strip()[:100]
        if term:
            where.append(
                "(s.group_name LIKE ? OR s.group_id LIKE ? OR s.self_id LIKE ?)"
            )
            args.extend([f"%{term}%"] * 3)
        if scope_id is not None:
            where.append("s.id=?")
            args.append(scope_id)
        clause = " AND ".join(where)
        with self.storage.read() as db:
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM scopes s WHERE {clause}", args
                ).fetchone()[0]
            )
            rows = db.execute(
                f"""SELECT s.id,s.platform_id,s.self_id,s.group_id,s.group_name,s.created_at,
                           (SELECT COUNT(*) FROM members m WHERE m.scope_id=s.id AND m.is_present=1) AS member_count,
                           (SELECT MAX(o.created_at) FROM operation_log o WHERE o.scope_id=s.id) AS last_operation_at,
                           (SELECT value_json FROM settings WHERE scope_key='scope:'||s.id) AS override_json
                    FROM scopes s WHERE {clause}
                    ORDER BY last_operation_at DESC NULLS LAST,s.id LIMIT ? OFFSET ?""",
                (*args, limit, offset),
            ).fetchall()
        access = AccessService()
        items = []
        for row in rows:
            item = dict(row)
            override = json.loads(item.pop("override_json") or "{}")
            config, _ = self.storage.get_settings(int(row["id"]))
            item["override_count"] = _leaf_count(override)
            item["enabled"] = bool(config["enabled"])
            item["allowed"] = access.group_allowed(
                config,
                Scope(row["platform_id"], row["self_id"], row["group_id"]),
            )
            items.append(item)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def members(
        self, scope_id: int, *, query: str, limit: int, offset: int
    ) -> dict[str, Any]:
        """按群名片、昵称或 QQ 号查找成员；已退群的排在后面。"""

        where = ["m.scope_id=?"]
        args: list[Any] = [scope_id]
        term = query.strip()[:100]
        if term:
            where.append("(m.card LIKE ? OR m.nickname LIKE ? OR m.user_id LIKE ?)")
            args.extend([f"%{term}%"] * 3)
        clause = " AND ".join(where)
        with self.storage.read() as db:
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM members m WHERE {clause}", args
                ).fetchone()[0]
            )
            rows = db.execute(
                f"""SELECT m.user_id,m.card,m.nickname,m.is_present,m.is_known_bot,m.last_observed_at,
                           (SELECT COUNT(*) FROM relationships r JOIN periods p ON p.id=r.period_id AND p.state='current'
                            WHERE r.scope_id=m.scope_id AND r.owner_id=m.user_id AND r.state='active') AS relationships,
                           (SELECT MAX(o.created_at) FROM operation_log o
                            WHERE o.scope_id=m.scope_id AND o.actor_id=m.user_id) AS last_operation_at
                    FROM members m WHERE {clause}
                    ORDER BY m.is_present DESC,last_operation_at DESC NULLS LAST,m.user_id LIMIT ? OFFSET ?""",
                (*args, limit, offset),
            ).fetchall()
        items = [
            {
                "user_id": str(row["user_id"]),
                "name": str(row["card"] or row["nickname"] or row["user_id"]),
                "nickname": str(row["nickname"]),
                "present": bool(row["is_present"]),
                "bot": bool(row["is_known_bot"]),
                "relationships": int(row["relationships"]),
                "last_operation_at": row["last_operation_at"],
            }
            for row in rows
        ]
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def history(
        self,
        scope_id: int,
        *,
        since: int | None = None,
        until: int | None = None,
        user_id: str | None = None,
        kind: str | None = None,
        outcome: str | None = None,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """操作历史。``user_id`` 匹配发起人、对象与被抢的人。"""

        where = ["o.scope_id=?"]
        args: list[Any] = [scope_id]
        if since is not None:
            where.append("o.created_at>=?")
            args.append(since)
        if until is not None:
            where.append("o.created_at<=?")
            args.append(until)
        if kind:
            kinds = _KIND_GROUPS.get(kind, (kind,))
            where.append("o.kind IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(kinds))
        if outcome:
            if outcome not in {"success", "failure"}:
                raise ValueError("结果筛选无效。")
            codes = [
                code
                for code, (_label, ok) in RESULT_LABELS.items()
                if ok == (outcome == "success")
            ]
            where.append("o.result_code IN (SELECT value FROM json_each(?))")
            args.append(json.dumps(codes))
        if user_id:
            fields = (
                "recipient_id",
                "candidate.subject_id",
                "subject_id",
                "owner_id",
                "spec.user_id",
                "spec.source_id",
                "spec.target_id",
                "before.owner_id",
            )
            matches = " OR ".join(
                f"json_extract(o.data_json,'$.{field}')=?" for field in fields
            )
            where.append(
                f"""(o.actor_id=? OR {matches} OR COALESCE(json_extract(o.data_json,'$.new_relationship_id'),
                     json_extract(o.data_json,'$.relationship_id')) IN
                     (SELECT id FROM relationships WHERE scope_id=? AND (subject_id=? OR source_owner_id=?)))"""
            )
            args.extend([user_id] * (len(fields) + 1) + [scope_id, user_id, user_id])
        clause = " AND ".join(where)
        with self.storage.read() as db:
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM operation_log o WHERE {clause}", args
                ).fetchone()[0]
            )
            rows = db.execute(
                f"SELECT o.* FROM operation_log o WHERE {clause} ORDER BY o.created_at DESC,o.id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            ).fetchall()
            items = describe_operations(db, scope_id, rows)
        return {"items": items, "total": total, "limit": limit, "offset": offset}

    def sentiment(
        self,
        scope_id: int | None,
        *,
        user_id: str | None,
        status: str | None,
        since: int,
        limit: int,
        offset: int,
    ) -> dict[str, Any]:
        """好感度评估批次，分页；``week`` 是 ``since`` 以来各结果的批次数。"""

        scoped = "o.kind='sentiment_adjust' AND (:scope IS NULL OR o.scope_id=:scope)"
        where = [scoped]
        if user_id:
            where.append(
                """EXISTS(SELECT 1 FROM json_each(o.data_json,'$.adjustments') j
                          WHERE json_extract(j.value,'$.source_id')=:user
                             OR json_extract(j.value,'$.target_id')=:user)"""
            )
        if status:
            where.append("o.result_code=:status")
        clause = " AND ".join(where)
        values = {
            "scope": scope_id,
            "user": user_id,
            "status": status,
            "since": since,
            "limit": limit,
            "offset": offset,
        }
        with self.storage.read() as db:
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM operation_log o WHERE {clause}", values
                ).fetchone()[0]
            )
            rows = db.execute(
                f"""SELECT o.id,o.created_at,o.scope_id,o.result_code,o.data_json,s.group_id,s.group_name
                    FROM operation_log o JOIN scopes s ON s.id=o.scope_id WHERE {clause}
                    ORDER BY o.created_at DESC,o.id DESC LIMIT :limit OFFSET :offset""",
                values,
            ).fetchall()
            week = {
                str(row[0]): int(row[1])
                for row in db.execute(
                    f"SELECT o.result_code,COUNT(*) FROM operation_log o WHERE {scoped} AND o.created_at>=:since GROUP BY o.result_code",
                    values,
                )
            }
            batches = [(row, json.loads(row["data_json"])) for row in rows]
            people: dict[int, set[str]] = {}
            for row, data in batches:
                for item in data.get("adjustments", []):
                    people.setdefault(int(row["scope_id"]), set()).update(
                        (str(item["source_id"]), str(item["target_id"]))
                    )
            names = {
                scope: member_names(db, scope, ids) for scope, ids in people.items()
            }
        items = []
        for row, data in batches:
            known = names.get(int(row["scope_id"]), {})
            items.append(
                {
                    "id": row["id"],
                    "created_at": int(row["created_at"]),
                    "scope_id": int(row["scope_id"]),
                    "group": row["group_name"] or f"群 {row['group_id']}",
                    "status": row["result_code"],
                    "status_label": result_label(str(row["result_code"])),
                    # 旧记录没有这些统计，页面据此显示“无统计”。
                    "stats": {
                        key: int(data[key])
                        for key in ("messages", "segments", "dropped", "scored")
                        if key in data
                    },
                    "adjustments": [
                        {
                            "source_id": str(item["source_id"]),
                            "source_name": known.get(
                                item["source_id"], item["source_id"]
                            ),
                            "target_id": str(item["target_id"]),
                            "target_name": known.get(
                                item["target_id"], item["target_id"]
                            ),
                            "delta": int(item["delta"]),
                        }
                        for item in data.get("adjustments", [])
                    ],
                }
            )
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "week": week,
        }
