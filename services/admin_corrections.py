"""管理员纠错：结束关系、修正亲密度与活跃度、清零计数、重置当前周期。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..models.errors import StorageError
from .plans import (
    AuditEntry,
    PlanContext,
    PlanDraft,
    PlanKind,
    PlanOutcome,
    change,
    describe_member,
    describe_scope,
    summarize,
)
from .storage import SQLiteStorage

_COUNTERS = {
    "normal_draws": "普通抽取",
    "designated_draws": "指定抽取",
    "steal_attempts": "抢夺次数",
    "force_attempts": "强娶次数",
    "stolen_successes": "抢夺成功",
    "divorces": "离婚次数",
}
_MODES = {"wife": "老婆", "husband": "老公", "member": "娶群友"}
_ACTIONS = {
    "relationship_end": "结束关系",
    "intimacy_set": "修改亲密度",
    "activity_set": "修改活跃度",
    "counter_reset": "清零每日计数",
    "period_reset_relations": "重置关系",
    "period_reset_counters": "重置每日数据",
}


def _require_members(
    db: sqlite3.Connection, scope_id: int, spec: Mapping[str, Any]
) -> None:
    """QQ 号必须在本群出现过（含已退群的成员），避免输错号码后写入无主数据。"""

    for key in ("user_id", "source_id", "target_id"):
        user_id = spec.get(key)
        if user_id is None:
            continue
        known = db.execute(
            """SELECT 1 FROM members WHERE scope_id=:scope AND user_id=:user
               UNION ALL SELECT 1 FROM daily_counters WHERE scope_id=:scope AND user_id=:user
               UNION ALL SELECT 1 FROM intimacy_edges WHERE scope_id=:scope AND (source_id=:user OR target_id=:user)
               UNION ALL SELECT 1 FROM activity_seconds WHERE scope_id=:scope AND user_id=:user
               LIMIT 1""",
            {"scope": scope_id, "user": user_id},
        ).fetchone()
        if known is None:
            raise ValueError(f"本群没有 QQ 号为 {user_id} 的成员记录，请核对号码。")


def _period_note(db: sqlite3.Connection, period_id: str) -> str:
    row = db.execute(
        "SELECT starts_at,ends_at,timezone FROM periods WHERE id=?", (period_id,)
    ).fetchone()
    start, end = (
        datetime.fromtimestamp(int(row[key]), ZoneInfo(row["timezone"])).strftime(
            "%m-%d %H:%M"
        )
        for key in ("starts_at", "ends_at")
    )
    return f"当前周期：{start} 至 {end}"


def _local_time(db: sqlite3.Connection, scope_id: int, second: int) -> str:
    row = db.execute(
        "SELECT timezone FROM periods WHERE scope_id=? ORDER BY sequence DESC LIMIT 1",
        (scope_id,),
    ).fetchone()
    zone = ZoneInfo(row["timezone"] if row else "Asia/Shanghai")
    return datetime.fromtimestamp(second, zone).strftime("%Y-%m-%d %H:%M:%S")


class AdminCorrectionService:
    def __init__(self, storage: SQLiteStorage) -> None:
        self.storage = storage

    def plan_kinds(self) -> list[PlanKind]:
        return [
            PlanKind(f"members.{action}", self.prepare, apply=self.apply)
            for action in _ACTIONS
        ]

    def prepare(self, context: PlanContext, payload: Mapping[str, Any]) -> PlanDraft:
        action = context.kind.removeprefix("members.")
        scope_id = payload.get("scope_id")
        if isinstance(scope_id, bool) or not isinstance(scope_id, int) or scope_id < 1:
            raise ValueError("纠错操作必须指定群。")
        spec = self._normalize_spec(action, payload)
        if action.startswith("period_reset") and not payload.get("reason"):
            reason = (
                f"管理员{_ACTIONS[action]}（{_MODES.get(spec['mode'], '全部玩法')}）"
            )
        else:
            reason = self._text(payload.get("reason"), "纠错理由", 500)
        config_revision = self._config_revision(scope_id)
        with self.storage.read() as db:
            scope = describe_scope(db, scope_id)
            _require_members(db, scope_id, spec)
            target, before, after = self._capture(
                db, scope_id, action, spec, reason, context.now
            )
            summary = self._summarize(db, scope, action, spec, before, after)
        data = {
            "scope_id": scope_id,
            "action": action,
            "spec": spec,
            "reason": reason,
            "target": target,
            "before": before,
            "config_revision": config_revision,
        }
        return PlanDraft(
            summary=summary,
            data=data,
            details={
                "action": action,
                "scope_id": scope_id,
                "target": target,
                "reason": reason,
                "before": before,
                "after": after,
            },
            scope_id=scope_id,
        )

    def apply(
        self,
        db: sqlite3.Connection,
        context: PlanContext,
        data: dict[str, Any],
        _choices: Mapping[str, Any],
    ) -> PlanOutcome:
        scope_id, action, spec = data["scope_id"], data["action"], data["spec"]
        config_revision = self._config_revision(scope_id)
        if config_revision != data["config_revision"]:
            raise StorageError("配置版本已变化，请重新生成计划。")
        target, before, after = self._capture(
            db, scope_id, action, spec, data["reason"], context.now
        )
        if target != data["target"] or before != data["before"]:
            raise StorageError("目标数据已变化，请重新生成计划。")
        self._apply(db, action, scope_id, spec, after, context.now)
        details = {"spec": spec, "before": before, "after": after}
        period = db.execute(
            "SELECT id FROM periods WHERE scope_id=? AND state='current'", (scope_id,)
        ).fetchone()
        db.execute(
            "INSERT INTO operation_log(id,scope_id,period_id,mode,kind,actor_id,actor_type,result_code,config_revision,data_json,reason,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                str(uuid.uuid4()),
                scope_id,
                period["id"] if period else None,
                None if spec.get("mode") == "all" else spec.get("mode"),
                action,
                context.actor,
                "dashboard",
                "ADMIN_APPLIED",
                config_revision,
                json.dumps(details, ensure_ascii=False),
                data["reason"],
                context.now,
            ),
        )
        return PlanOutcome(
            result={
                "applied": True,
                "action": action,
                "scope_id": scope_id,
                "target": target,
                **details,
            },
            audit=AuditEntry(action, "correction", target, details, data["reason"]),
        )

    @staticmethod
    def _summarize(
        db: sqlite3.Connection,
        scope: dict[str, Any],
        action: str,
        spec: dict[str, Any],
        before: dict[str, Any],
        after: dict[str, Any],
    ) -> dict[str, Any]:
        """管理页确认框用的完整说明：哪个机器人、哪个群、谁对谁、改成什么。"""

        title = _ACTIONS[action]

        def member(user_id: str, role: str) -> dict[str, Any]:
            return describe_member(db, scope["scope_id"], user_id, role)

        def shown(person: dict[str, Any]) -> str:
            return (
                f"{person['name']}（{person['id']}）"
                if person["name"]
                else person["id"]
            )

        if action.startswith("period_reset"):
            mode = "全部玩法" if spec["mode"] == "all" else _MODES[spec["mode"]]
            if action == "period_reset_relations":
                changes = [change("当前关系", before["active_relationships"], 0)]
                notes = [
                    f"保留 {before['pending_invites_retained']} 个待处理赠送、每日计数、历史和统计。"
                ]
            else:
                changes = [change("每日计数记录", before["counter_rows"], 0)]
                notes = ["保留关系、待处理赠送、历史和统计。"]
            return summarize(
                f"{title}（{mode}）",
                scope=scope,
                changes=changes,
                notes=[_period_note(db, before["period_id"]), *notes],
            )
        if action == "relationship_end":
            row = db.execute(
                """SELECT r.owner_id,r.subject_kind,r.subject_id,r.mode,s.name
                   FROM relationships r JOIN subject_snapshots s ON s.id=r.snapshot_id WHERE r.id=?""",
                (spec["relationship_id"],),
            ).fetchone()
            owner = member(str(row["owner_id"]), "持有者")
            subject = {
                "role": "群友" if row["subject_kind"] == "member" else "角色",
                "id": str(row["subject_id"]),
                "name": str(row["name"]),
            }
            invites = after["invalidated_invites"]
            return summarize(
                f"{title}（{_MODES[row['mode']]}）",
                scope=scope,
                subjects=[owner, subject],
                direction=f"{shown(owner)} → {shown(subject)}",
                changes=[change("关系状态", "进行中", "已结束")],
                notes=[f"同时作废 {invites} 个待处理赠送。"] if invites else [],
            )
        if action == "intimacy_set":
            source = member(spec["source_id"], "发起方")
            target = member(spec["target_id"], "对象")
            return summarize(
                title,
                scope=scope,
                subjects=[source, target],
                direction=f"{shown(source)} → {shown(target)}",
                changes=[change("亲密度", before["score"], after["score"])],
                notes=["亲密度是单向的，反方向的分数不变。"],
            )
        person = member(spec["user_id"], "成员")
        if action == "activity_set":
            return summarize(
                title,
                scope=scope,
                subjects=[person],
                changes=[
                    change("消息数", before["message_count"], after["message_count"])
                ],
                notes=[
                    f"记录时间：{_local_time(db, scope['scope_id'], spec['observed_second'])}",
                    *(
                        [
                            "改为 0 条会删除这一秒的记录；当天没有其他发言时，活跃天数也会减少。"
                        ]
                        if after["message_count"] == 0
                        else []
                    ),
                ],
            )
        return summarize(
            f"{title}（{_MODES[spec['mode']]}）",
            scope=scope,
            subjects=[person],
            changes=[
                change(_COUNTERS[name], before[name], 0) for name in spec["fields"]
            ],
        )

    def _normalize_spec(
        self, action: str, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        if action in {"period_reset_relations", "period_reset_counters"}:
            mode = payload.get("mode")
            if mode not in {*_MODES, "all"}:
                raise ValueError("mode 必须为 wife、husband、member 或 all。")
            return {"mode": mode}
        if action == "relationship_end":
            relationship_id = self._text(
                payload.get("relationship_id"), "relationship_id", 128
            )
            return {"relationship_id": relationship_id}
        if action == "intimacy_set":
            source = self._text(payload.get("source_id"), "source_id", 128)
            target = self._text(payload.get("target_id"), "target_id", 128)
            if source == target:
                raise ValueError("亲密度源与目标不能相同。")
            return {
                "source_id": source,
                "target_id": target,
                "score": self._integer(payload.get("score"), "score", 0, 2_000_000_000),
            }
        if action == "activity_set":
            return {
                "user_id": self._text(payload.get("user_id"), "user_id", 128),
                "observed_second": self._integer(
                    payload.get("observed_second"), "observed_second", 0, 9_999_999_999
                ),
                "message_count": self._integer(
                    payload.get("message_count"), "message_count", 0, 2_000_000_000
                ),
            }
        mode = self._mode(payload.get("mode"))
        user_id = self._text(payload.get("user_id"), "user_id", 128)
        fields = payload.get("fields")
        if (
            not isinstance(fields, list)
            or not fields
            or any(field not in _COUNTERS for field in fields)
            or len(set(fields)) != len(fields)
        ):
            raise ValueError("fields 必须选择至少一项可重置计数。")
        return {"mode": mode, "user_id": user_id, "fields": sorted(fields)}

    def _capture(
        self,
        db: sqlite3.Connection,
        scope_id: int,
        action: str,
        spec: dict[str, Any],
        reason: str,
        now: int,
    ) -> tuple[str, dict[str, Any], dict[str, Any]]:
        if action in {"period_reset_relations", "period_reset_counters"}:
            period = self._current_period(db, scope_id)
            mode = spec["mode"]
            mode_sql = "" if mode == "all" else " AND mode=?"
            params = (scope_id, period) if mode == "all" else (scope_id, period, mode)
            if action == "period_reset_relations":
                rows = db.execute(
                    f"SELECT id,mode,owner_id,subject_id,slot_kind,version FROM relationships WHERE scope_id=? AND period_id=? AND state='active'{mode_sql} ORDER BY id",
                    params,
                ).fetchall()
                invite_count = int(
                    db.execute(
                        f"""SELECT COUNT(*) FROM gift_invites WHERE scope_id=? AND period_id=? AND state='pending'
                         AND relationship_id IN (SELECT id FROM relationships WHERE scope_id=? AND period_id=? AND state='active'{mode_sql})""",
                        (*params[:2], *params),
                    ).fetchone()[0]
                )
                before = {
                    "period_id": period,
                    "active_relationships": len(rows),
                    "normal_relationships": sum(
                        row["slot_kind"] == "normal" for row in rows
                    ),
                    "steal_slot_relationships": sum(
                        row["slot_kind"] == "steal" for row in rows
                    ),
                    "designated_relationships": sum(
                        row["slot_kind"] == "designated" for row in rows
                    ),
                    "pending_invites_retained": invite_count,
                    "fingerprint": self._rows_hash(rows),
                }
                after = {
                    "period_id": period,
                    "active_relationships": 0,
                    "pending_invites_retained": invite_count,
                    "normal_draws_unchanged": True,
                    "designated_draws_unchanged": True,
                }
            else:
                rows = db.execute(
                    f"""SELECT mode,user_id,normal_draws,designated_draws,steal_attempts,force_attempts,stolen_successes,divorces,last_steal_at
                         FROM daily_counters WHERE scope_id=? AND period_id=?{mode_sql} ORDER BY mode,user_id""",
                    params,
                ).fetchall()
                before = {
                    "period_id": period,
                    "counter_rows": len(rows),
                    "fingerprint": self._rows_hash(rows),
                }
                after = {
                    "period_id": period,
                    "counter_rows_reset": len(rows),
                    "relationships_unchanged": True,
                }
            return f"{period}:{mode}", before, after
        if action == "relationship_end":
            row = db.execute(
                "SELECT id,period_id,mode,owner_id,slot_kind,state,version,ended_at,end_reason FROM relationships WHERE id=? AND scope_id=?",
                (spec["relationship_id"], scope_id),
            ).fetchone()
            if row is None or row["state"] != "active":
                raise ValueError("关系不存在或已结束。")
            before = dict(row)
            pending_invites = int(
                db.execute(
                    "SELECT COUNT(*) FROM gift_invites WHERE relationship_id=? AND state='pending'",
                    (spec["relationship_id"],),
                ).fetchone()[0]
            )
            before["pending_invites"] = pending_invites
            after = {
                "state": "ended",
                "ended_at": now,
                "end_reason": reason,
                "invalidated_invites": pending_invites,
            }
            return str(row["id"]), before, after
        if action == "intimacy_set":
            row = db.execute(
                "SELECT score,updated_at FROM intimacy_edges WHERE scope_id=? AND source_id=? AND target_id=?",
                (scope_id, spec["source_id"], spec["target_id"]),
            ).fetchone()
            target = f"{spec['source_id']}->{spec['target_id']}"
            before = {
                "score": int(row["score"]) if row else 0,
                "exists": row is not None,
            }
            return target, before, {"score": spec["score"], "exists": True}
        if action == "activity_set":
            row = db.execute(
                "SELECT message_count FROM activity_seconds WHERE scope_id=? AND user_id=? AND observed_second=?",
                (scope_id, spec["user_id"], spec["observed_second"]),
            ).fetchone()
            target = f"{spec['user_id']}@{spec['observed_second']}"
            before = {
                "message_count": int(row["message_count"]) if row else 0,
                "exists": row is not None,
            }
            return (
                target,
                before,
                {"message_count": spec["message_count"], "exists": True},
            )
        period = self._current_period(db, scope_id)
        row = db.execute(
            "SELECT normal_draws,designated_draws,steal_attempts,force_attempts,stolen_successes,divorces FROM daily_counters WHERE scope_id=? AND period_id=? AND mode=? AND user_id=?",
            (scope_id, period, spec["mode"], spec["user_id"]),
        ).fetchone()
        before = {
            "exists": row is not None,
            **{field: int(row[field]) if row else 0 for field in spec["fields"]},
        }
        return (
            f"{period}:{spec['mode']}:{spec['user_id']}",
            before,
            {
                "exists": True,
                "period_id": period,
                **{field: 0 for field in spec["fields"]},
            },
        )

    def _apply(
        self,
        db: sqlite3.Connection,
        action: str,
        scope_id: int,
        spec: dict[str, Any],
        after: dict[str, Any],
        now: int,
    ) -> None:
        if action == "period_reset_relations":
            mode_sql = "" if spec["mode"] == "all" else " AND mode=?"
            params = (
                (scope_id, after["period_id"])
                if spec["mode"] == "all"
                else (scope_id, after["period_id"], spec["mode"])
            )
            db.execute(
                f"""UPDATE relationships SET state='ended',ended_at=?,end_reason='admin:period_reset',version=version+1
                    WHERE scope_id=? AND period_id=? AND state='active'{mode_sql}""",
                (now, *params),
            )
        elif action == "period_reset_counters":
            mode_sql = "" if spec["mode"] == "all" else " AND mode=?"
            params = (
                (scope_id, after["period_id"])
                if spec["mode"] == "all"
                else (scope_id, after["period_id"], spec["mode"])
            )
            db.execute(
                f"""UPDATE daily_counters SET normal_draws=0,designated_draws=0,steal_attempts=0,force_attempts=0,stolen_successes=0,divorces=0,last_steal_at=NULL
                    WHERE scope_id=? AND period_id=?{mode_sql}""",
                params,
            )
        elif action == "relationship_end":
            db.execute(
                "UPDATE relationships SET state='ended',ended_at=?,end_reason=?,version=version+1 WHERE id=? AND scope_id=? AND state='active'",
                (
                    now,
                    "admin:" + str(after["end_reason"]),
                    spec["relationship_id"],
                    scope_id,
                ),
            )
            db.execute(
                "UPDATE gift_invites SET state='invalidated',finalized_at=?,reason='relationship-ended' WHERE relationship_id=? AND state='pending'",
                (now, spec["relationship_id"]),
            )
        elif action == "intimacy_set":
            db.execute(
                "INSERT INTO intimacy_edges(scope_id,source_id,target_id,score,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(scope_id,source_id,target_id) DO UPDATE SET score=excluded.score,updated_at=excluded.updated_at",
                (scope_id, spec["source_id"], spec["target_id"], spec["score"], now),
            )
        elif action == "activity_set" and spec["message_count"] == 0:
            # 改成 0 条等于该秒没有发言：删除记录，否则仍会计入活跃天数。
            db.execute(
                "DELETE FROM activity_seconds WHERE scope_id=? AND user_id=? AND observed_second=?",
                (scope_id, spec["user_id"], spec["observed_second"]),
            )
        elif action == "activity_set":
            db.execute(
                "INSERT INTO activity_seconds(scope_id,user_id,observed_second,message_count) VALUES(?,?,?,?) ON CONFLICT(scope_id,user_id,observed_second) DO UPDATE SET message_count=excluded.message_count",
                (
                    scope_id,
                    spec["user_id"],
                    spec["observed_second"],
                    spec["message_count"],
                ),
            )
        else:
            period = (
                after["period_id"]
                if "period_id" in after
                else self._current_period(db, scope_id)
            )
            row = db.execute(
                "SELECT 1 FROM daily_counters WHERE scope_id=? AND period_id=? AND mode=? AND user_id=?",
                (scope_id, period, spec["mode"], spec["user_id"]),
            ).fetchone()
            if row is None:
                db.execute(
                    "INSERT INTO daily_counters(scope_id,period_id,mode,user_id) VALUES(?,?,?,?)",
                    (scope_id, period, spec["mode"], spec["user_id"]),
                )
            for field in spec["fields"]:
                db.execute(
                    f"UPDATE daily_counters SET {field}=0 WHERE scope_id=? AND period_id=? AND mode=? AND user_id=?",
                    (scope_id, period, spec["mode"], spec["user_id"]),
                )

    def _config_revision(self, scope_id: int) -> str:
        _global, global_revision = self.storage.get_settings()
        _scope, scope_revision = self.storage.get_settings(scope_id)
        return f"global:{global_revision};scope:{scope_revision}"

    @staticmethod
    def _current_period(db: sqlite3.Connection, scope_id: int) -> str:
        row = db.execute(
            "SELECT id FROM periods WHERE scope_id=? AND state='current'", (scope_id,)
        ).fetchone()
        if row is None:
            raise ValueError("该作用域没有当前周期。")
        return str(row["id"])

    @staticmethod
    def _rows_hash(rows: list[sqlite3.Row]) -> str:
        encoded = json.dumps(
            [dict(row) for row in rows],
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _mode(value: Any) -> str:
        if value not in _MODES:
            raise ValueError("mode 无效。")
        return value

    @staticmethod
    def _text(value: Any, label: str, maximum: int) -> str:
        if (
            not isinstance(value, str)
            or not value.strip()
            or len(value.strip()) > maximum
        ):
            raise ValueError(f"{label}不能为空且最多 {maximum} 个字符。")
        return value.strip()

    @staticmethod
    def _integer(value: Any, label: str, minimum: int, maximum: int) -> int:
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or not minimum <= value <= maximum
        ):
            raise ValueError(f"{label} 必须是 {minimum} 到 {maximum} 之间的整数。")
        return value
