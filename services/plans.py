"""管理端写操作的统一流程：生成计划 → 管理员核对 → 提交。

每种操作登记为一个 ``PlanKind``：``prepare`` 校验参数并给出摘要与提交所需的数据快照，
``apply`` 在计划自己的事务里写库（一步完成、可安全重试）；需要下载、逐角色提交或替换
整个数据库的操作用 ``run``，自行控制事务。

计划编号就是幂等键：同一计划重复提交返回第一次的结果，不再需要单独的请求编号。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import shutil
import uuid
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from sqlite3 import Connection, Row
from typing import Any

from ..models.errors import StorageError
from .storage import SQLiteStorage

PLAN_TTL_SECONDS = 600


@dataclass(frozen=True, slots=True)
class PlanDraft:
    """``prepare`` 的结果。``details`` 返回给管理页，``data`` 只在提交时使用。"""

    summary: dict[str, Any]
    data: dict[str, Any]
    details: dict[str, Any] = field(default_factory=dict)
    scope_id: int | None = None
    ttl: int = PLAN_TTL_SECONDS


@dataclass(frozen=True, slots=True)
class AuditEntry:
    action: str
    entity_kind: str
    entity_id: str
    details: Mapping[str, Any]
    reason: str = ""


@dataclass(frozen=True, slots=True)
class PlanOutcome:
    result: dict[str, Any]
    audit: AuditEntry | None = None


@dataclass(slots=True)
class PlanContext:
    """传给各操作的上下文；``stage`` 是本计划专用的暂存目录，需要时自行创建。"""

    plan_id: str
    kind: str
    actor: str
    now: int
    stage: Path
    upload: Path | None = None
    progress: dict[str, Any] = field(default_factory=dict)
    _row: dict[str, Any] = field(default_factory=dict)
    finished: dict[str, Any] | None = None

    def save_progress(self, db: Connection) -> None:
        """记录 ``run`` 的进度；中断后再次提交时从 ``progress`` 继续。"""

        db.execute(
            "UPDATE plans SET result_json=? WHERE id=?",
            (json.dumps(self.progress, ensure_ascii=False), self.plan_id),
        )

    def finish(self, db: Connection, outcome: PlanOutcome) -> None:
        """登记结果与审计。``run`` 可在自己的最后一个事务里调用，使两者同时生效。

        恢复备份会换掉整个数据库，计划行不一定还在，所以整行写入而不是更新。
        """

        if outcome.audit is not None:
            write_audit(db, outcome.audit, self.actor, self.plan_id, self.now)
        db.execute(
            """INSERT INTO plans(id,actor,kind,scope_id,state,summary_json,data_json,choices_hash,result_json,created_at,expires_at)
               VALUES(?,?,?,?,'done',?,'{}',?,?,?,?) ON CONFLICT(id) DO UPDATE SET state='done',data_json='{}',
               choices_hash=excluded.choices_hash,result_json=excluded.result_json""",
            (
                self.plan_id,
                self.actor,
                self.kind,
                self._row["scope_id"],
                self._row["summary_json"],
                self._row["choices_hash"],
                json.dumps(outcome.result, ensure_ascii=False),
                self._row["created_at"],
                self._row["expires_at"],
            ),
        )
        self.finished = outcome.result


Prepare = Callable[[PlanContext, Mapping[str, Any]], "PlanDraft | Awaitable[PlanDraft]"]
Apply = Callable[
    [Connection, PlanContext, dict[str, Any], Mapping[str, Any]], PlanOutcome
]
Run = Callable[
    [PlanContext, dict[str, Any], Mapping[str, Any]],
    "PlanOutcome | Awaitable[PlanOutcome]",
]
# 提交成功后的收尾（如重置运行时）；失败只记录，不影响已提交的结果。
After = Callable[[dict[str, Any]], "Awaitable[None] | None"]


@dataclass(frozen=True, slots=True)
class PlanKind:
    name: str
    prepare: Prepare
    apply: Apply | None = None
    run: Run | None = None
    after: After | None = None


class PlanService:
    def __init__(self, storage: SQLiteStorage) -> None:
        self.storage = storage
        self.stage_root = storage.database_path.parent / "staging" / "plans"
        self._kinds: dict[str, PlanKind] = {}
        self._running: set[str] = set()

    def register(self, kinds: Iterable[PlanKind]) -> None:
        for kind in kinds:
            if (kind.apply is None) == (kind.run is None):
                raise ValueError(f"{kind.name} 必须且只能提供 apply 或 run。")
            self._kinds[kind.name] = kind

    async def create(
        self,
        name: str,
        params: Mapping[str, Any],
        *,
        actor: str,
        now: int,
        upload: Path | None = None,
    ) -> dict[str, Any]:
        kind = self._kinds.get(name)
        if kind is None:
            raise ValueError("操作类型无效。")
        if not isinstance(params, Mapping):
            raise TypeError("params 必须是 JSON 对象。")
        plan_id = str(uuid.uuid4())
        context = PlanContext(
            plan_id=plan_id,
            kind=name,
            actor=actor,
            now=now,
            stage=self.stage_root / plan_id,
            upload=upload,
        )
        try:
            draft = await _call(kind.prepare, context, params)
            await asyncio.to_thread(self._insert, context, draft)
        except BaseException:
            await asyncio.to_thread(shutil.rmtree, context.stage, ignore_errors=True)
            raise
        return {
            "plan_id": plan_id,
            "kind": name,
            "expires_at": now + draft.ttl,
            "summary": draft.summary,
            "details": draft.details,
        }

    async def commit(
        self,
        plan_id: str,
        choices: Mapping[str, Any] | None = None,
        *,
        actor: str,
        now: int,
    ) -> dict[str, Any]:
        choices = {} if choices is None else choices
        if not isinstance(choices, Mapping):
            raise TypeError("choices 必须是 JSON 对象。")
        digest = _digest(choices)
        if plan_id in self._running:
            raise StorageError("该计划正在提交，请稍候。")
        # 后续都在事件循环里登记与移除，不存在并发窗口。
        self._running.add(plan_id)
        try:
            row = await asyncio.to_thread(self._load, plan_id, actor)
            kind = self._kinds.get(row["kind"])
            if kind is None:
                raise StorageError("该计划的操作类型已不受支持，请重新生成。")
            if kind.apply is not None:
                result, replayed = await asyncio.to_thread(
                    self._commit_atomic, kind, plan_id, choices, digest, actor, now
                )
            else:
                result, replayed = await self._commit_staged(
                    kind, plan_id, choices, digest, actor, now
                )
        finally:
            self._running.discard(plan_id)
        if not replayed:
            await asyncio.to_thread(
                shutil.rmtree, self.stage_root / plan_id, ignore_errors=True
            )
            if kind.after is not None:
                await _finish_after(kind, result)
        return result

    def _insert(self, context: PlanContext, draft: PlanDraft) -> None:
        with self.storage.transaction() as db:
            db.execute(
                """INSERT INTO plans(id,actor,kind,scope_id,state,summary_json,data_json,created_at,expires_at)
                   VALUES(?,?,?,?,'ready',?,?,?,?)""",
                (
                    context.plan_id,
                    context.actor,
                    context.kind,
                    draft.scope_id,
                    json.dumps(draft.summary, ensure_ascii=False),
                    json.dumps(draft.data, ensure_ascii=False, allow_nan=False),
                    context.now,
                    context.now + draft.ttl,
                ),
            )

    def _load(self, plan_id: str, actor: str) -> Row:
        with self.storage.read() as db:
            return _owned(db, plan_id, actor)

    def _claim(
        self, db: Connection, plan_id: str, digest: str, actor: str, now: int
    ) -> tuple[PlanContext, dict[str, Any]] | dict[str, Any]:
        """返回可提交的上下文；已提交过的计划直接返回当时的结果。"""

        row = _owned(db, plan_id, actor)
        if row["state"] == "done":
            if row["choices_hash"] != digest:
                raise StorageError("该计划已按其他选项提交，请重新生成。")
            return json.loads(row["result_json"])
        if row["state"] == "ready" and int(row["expires_at"]) < now:
            raise StorageError("计划已过期，请重新生成。")
        context = PlanContext(
            plan_id=plan_id,
            kind=row["kind"],
            actor=actor,
            now=now,
            stage=self.stage_root / plan_id,
            progress=json.loads(row["result_json"]) if row["result_json"] else {},
            _row={**dict(row), "choices_hash": digest},
        )
        return context, json.loads(row["data_json"])

    def _commit_atomic(
        self,
        kind: PlanKind,
        plan_id: str,
        choices: Mapping[str, Any],
        digest: str,
        actor: str,
        now: int,
    ) -> tuple[dict[str, Any], bool]:
        assert kind.apply is not None
        with self.storage.transaction() as db:
            claimed = self._claim(db, plan_id, digest, actor, now)
            if isinstance(claimed, dict):
                return claimed, True
            context, data = claimed
            outcome = kind.apply(db, context, data, choices)
            context.finish(db, outcome)
            return outcome.result, False

    async def _commit_staged(
        self,
        kind: PlanKind,
        plan_id: str,
        choices: Mapping[str, Any],
        digest: str,
        actor: str,
        now: int,
    ) -> tuple[dict[str, Any], bool]:
        assert kind.run is not None

        def start() -> tuple[PlanContext, dict[str, Any]] | dict[str, Any]:
            with self.storage.transaction() as db:
                claimed = self._claim(db, plan_id, digest, actor, now)
                if not isinstance(claimed, dict):
                    db.execute(
                        "UPDATE plans SET state='committing' WHERE id=?", (plan_id,)
                    )
                return claimed

        def complete(outcome: PlanOutcome) -> None:
            with self.storage.transaction() as db:
                context.finish(db, outcome)

        def release() -> None:
            # 失败的计划可以重试；过期时间不变。
            with self.storage.transaction() as db:
                db.execute(
                    "UPDATE plans SET state='ready' WHERE id=? AND state='committing'",
                    (plan_id,),
                )

        claimed = await asyncio.to_thread(start)
        if isinstance(claimed, dict):
            return claimed, True
        context, data = claimed
        try:
            outcome = await _call(kind.run, context, data, choices)
            if context.finished is None:
                await asyncio.to_thread(complete, outcome)
        except BaseException:
            await asyncio.to_thread(release)
            raise
        return outcome.result, False


def _owned(db: Connection, plan_id: str, actor: str) -> Row:
    row = db.execute(
        "SELECT * FROM plans WHERE id=? AND actor=?", (plan_id, actor)
    ).fetchone()
    if row is None:
        raise StorageError("计划不存在或已过期，请重新生成。")
    return row


async def _call(function: Callable[..., Any], *args: Any) -> Any:
    """协程直接等待；同步函数放到线程里，避免阻塞事件循环。"""

    if inspect.iscoroutinefunction(function):
        return await function(*args)
    return await asyncio.to_thread(function, *args)


async def _finish_after(kind: PlanKind, result: dict[str, Any]) -> None:
    from astrbot.api import logger

    assert kind.after is not None
    try:
        pending = kind.after(result)
        if inspect.isawaitable(pending):
            await pending
    except Exception:  # noqa: BLE001 - 数据已提交，收尾失败不能报成操作失败
        logger.warning("今日姻缘：%s 提交后的收尾失败。", kind.name, exc_info=True)


def _digest(value: Mapping[str, Any]) -> str:
    return hashlib.sha256(
        json.dumps(
            value,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        ).encode()
    ).hexdigest()


def write_audit(
    db: Connection, entry: AuditEntry, actor: str, plan_id: str, now: int
) -> None:
    db.execute(
        "INSERT INTO web_admin_audit(id,actor_username,action,entity_kind,entity_id,request_id,reason,details_json,created_at) VALUES(?,?,?,?,?,?,?,?,?)",
        (
            str(uuid.uuid4()),
            actor,
            entry.action,
            entry.entity_kind,
            entry.entity_id,
            plan_id,
            entry.reason,
            json.dumps(entry.details, ensure_ascii=False),
            now,
        ),
    )


class _RehearsalDone(Exception):
    pass


def rehearse(storage: SQLiteStorage, write: Callable[[Connection], Any]) -> Any:
    """在事务里试写一遍再回滚：计划阶段就能发现提交时才会触发的校验错误。"""

    result = None
    try:
        with storage.transaction() as db:
            result = write(db)
            raise _RehearsalDone
    except _RehearsalDone:
        return result


# --- 摘要 ---


def summarize(
    title: str,
    *,
    scope: Mapping[str, Any] | None = None,
    subjects: Iterable[Mapping[str, Any]] = (),
    direction: str | None = None,
    changes: Iterable[Mapping[str, Any]] = (),
    notes: Iterable[str] = (),
) -> dict[str, Any]:
    """各操作共用的摘要：群与机器人、涉及的人或对象、方向、改动前后。"""

    return {
        "title": title,
        "scope": dict(scope) if scope else None,
        "subjects": [dict(subject) for subject in subjects],
        "direction": direction,
        "changes": [dict(change) for change in changes],
        "notes": list(notes),
    }


def change(field_name: str, before: Any, after: Any) -> dict[str, Any]:
    return {"field": field_name, "before": before, "after": after}


def describe_scope(db: Connection, scope_id: int) -> dict[str, Any]:
    row = db.execute(
        "SELECT id,platform_id,self_id,group_id,group_name FROM scopes WHERE id=?",
        (scope_id,),
    ).fetchone()
    if row is None:
        raise ValueError("scope_id 不属于当前插件实例。")
    return {
        "scope_id": int(row["id"]),
        "platform_id": row["platform_id"],
        "self_id": row["self_id"],
        "group_id": row["group_id"],
        "group_name": row["group_name"],
    }


def describe_member(
    db: Connection, scope_id: int, user_id: str, role: str
) -> dict[str, Any]:
    row = db.execute(
        "SELECT nickname,card FROM members WHERE scope_id=? AND user_id=?",
        (scope_id, user_id),
    ).fetchone()
    name = str(row["card"] or row["nickname"] or "") if row else ""
    return {"role": role, "id": user_id, "name": name}
