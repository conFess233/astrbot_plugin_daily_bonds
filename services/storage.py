"""SQLite 迁移、作用域配置、周期推进与关系不变量入口。"""

from __future__ import annotations

import copy
import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..models.errors import StorageError
from ..models.scope import Scope
from .schema import Migrator
from .settings import (
    GLOBAL_ONLY_FIELDS,
    SCOPE_OVERRIDABLE,
    default_config,
    effective_config,
    merge_sparse,
    validate_config,
)

_NAMESPACE = uuid.UUID("1dc04dd2-af4f-4585-b350-0aa574597b9f")


class SQLiteStorage:
    """插件运行库。每次状态变更必须在短 BEGIN IMMEDIATE 事务中完成。"""

    def __init__(self, database_path: Path, schema_path: Path | None = None) -> None:
        self.database_path = database_path
        self.schema_path = (
            schema_path
            or Path(__file__).resolve().parents[1] / "resources" / "migrations"
        )
        self.migrator = Migrator(self.schema_path)
        self.connection: sqlite3.Connection | None = None
        self._lock = threading.RLock()
        # 只读连接单独加锁：sqlite3 连接不能被多个线程同时使用。
        # 加锁顺序固定为先写锁后读锁（见 close），读锁内不再获取写锁。
        self._reader: sqlite3.Connection | None = None
        self._read_lock = threading.Lock()
        # 每条群消息都要读取设置；按两级修订号缓存校验后的结果，
        # 其他写入方会递增修订号，恢复备份会重开连接并清空缓存。
        self._settings_cache: dict[
            int | None, tuple[tuple[int, int], dict[str, Any]]
        ] = {}

    def open(self) -> None:
        """打开运行库并迁移；损坏库或未知版本直接失败，不重建。"""

        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            self.database_path,
            timeout=5,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        self._settings_cache.clear()
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("PRAGMA busy_timeout=5000")
        connection.execute("PRAGMA journal_mode=WAL")
        # WAL 下 NORMAL 不会损坏数据库，进程崩溃也不丢已提交事务；只有断电或系统
        # 崩溃时可能丢失最后几次提交。换来每次提交不再强制刷盘。
        connection.execute("PRAGMA synchronous=NORMAL")
        self.connection = connection
        try:
            self._migrate()
            problems = connection.execute("PRAGMA quick_check").fetchall()
            if len(problems) != 1 or problems[0][0] != "ok":
                raise StorageError("SQLite quick_check 未通过，已停止插件初始化。")
            reader = sqlite3.connect(
                f"{self.database_path.resolve().as_uri()}?mode=ro",
                uri=True,
                timeout=5,
                isolation_level=None,
                check_same_thread=False,
            )
            reader.row_factory = sqlite3.Row
            reader.execute("PRAGMA busy_timeout=5000")
            self._reader = reader
        except Exception:
            connection.close()
            self.connection = None
            raise

    def close(self) -> None:
        """关闭连接并释放 SQLite 资源。"""

        with self._lock, self._read_lock:
            self._settings_cache.clear()
            if self._reader is not None:
                self._reader.close()
                self._reader = None
            if self.connection is not None:
                self.connection.close()
                self.connection = None

    def optimize(self) -> None:
        """大批删除后更新查询规划统计。删除腾出的页留在库内，由后续写入复用。"""

        with self._lock:
            self._connection().execute("PRAGMA optimize")

    @contextmanager
    def read(self) -> Iterator[sqlite3.Connection]:
        """只读查询：在独立连接的读事务中执行，WAL 下与写事务互不阻塞。

        当前线程已持有写锁时（如写事务中复查数据）沿用主连接，以便读到本事务
        尚未提交的写入，语义与直接持锁读取相同。块内不得再获取写锁或写入。
        """

        # RLock 没有公开的持有者查询，_is_owned 在 CPython 的两种实现中都存在。
        if self._lock._is_owned():
            yield self._connection()
            return
        with self._read_lock:
            reader = self._reader
            if reader is None:
                raise StorageError("SQLite 尚未打开。")
            # 显式读事务让同一块内的多条查询看到同一快照。
            reader.execute("BEGIN")
            try:
                yield reader
            finally:
                reader.rollback()

    @contextmanager
    def transaction(self, *, immediate: bool = True) -> Iterator[sqlite3.Connection]:
        """串行化单进程写事务，避免协程交错使用同一连接。"""

        with self._lock:
            connection = self._connection()
            connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            try:
                yield connection
            except Exception:
                connection.rollback()
                raise
            else:
                try:
                    connection.commit()
                except sqlite3.Error as exc:
                    connection.rollback()
                    raise StorageError(f"SQLite 提交失败：{exc}") from exc

    def ensure_scope(self, scope: Scope, umo: str, now: int) -> int:
        """创建或刷新机器人/群作用域，并返回本地数据库 ID。

        同一机器人号在同一个群只对应一个作用域：平台适配器改名后沿用原作用域，
        数据不会因为改名而从零开始。
        """

        if not all((scope.platform_id, scope.self_id, scope.group_id, umo)):
            raise StorageError("作用域身份字段不得为空。")
        with self.transaction() as db:
            existing = _scope_by_account(db, scope.self_id, scope.group_id)
            if existing is None:
                db.execute(
                    """INSERT INTO scopes(platform_id,self_id,group_id,umo,created_at)
                       VALUES(?,?,?,?,?)""",
                    (scope.platform_id, scope.self_id, scope.group_id, umo, now),
                )
                existing = _scope_by_account(db, scope.self_id, scope.group_id)
                assert existing is not None
                return existing
            # 适配器改名：已合并的旧行若占着新名字，先给它让出唯一键。
            db.execute(
                """UPDATE scopes SET platform_id=platform_id||'#merged'||id
                   WHERE platform_id=? AND self_id=? AND group_id=? AND id<>?""",
                (scope.platform_id, scope.self_id, scope.group_id, existing),
            )
            db.execute(
                "UPDATE scopes SET platform_id=?,umo=? WHERE id=?",
                (scope.platform_id, umo, existing),
            )
            return existing

    def get_scope_id(self, scope: Scope) -> int | None:
        with self._lock:
            return _scope_by_account(self._connection(), scope.self_id, scope.group_id)

    def get_settings(self, scope_id: int | None = None) -> tuple[dict[str, Any], int]:
        """返回全局值或指定群的全局合成快照与对应修订号。"""

        with self._lock:
            rows = (
                self._connection()
                .execute(
                    "SELECT scope_key,revision,value_json FROM settings WHERE scope_key IN (?, 'global')",
                    (f"scope:{scope_id}" if scope_id is not None else "global",),
                )
                .fetchall()
            )
        revisions = {row["scope_key"]: int(row["revision"]) for row in rows}
        key = (
            revisions.get("global", 0),
            revisions.get(f"scope:{scope_id}", 0) if scope_id is not None else 0,
        )
        cached = self._settings_cache.get(scope_id)
        if cached is not None and cached[0] == key:
            return copy.deepcopy(cached[1]), key[1] if scope_id is not None else key[0]
        value, revision = self._load_settings(rows, scope_id)
        self._settings_cache[scope_id] = (key, copy.deepcopy(value))
        return value, revision

    @staticmethod
    def _load_settings(
        rows: list[sqlite3.Row], scope_id: int | None
    ) -> tuple[dict[str, Any], int]:
        global_row = next((row for row in rows if row["scope_key"] == "global"), None)
        defaults = default_config()
        global_value = (
            merge_sparse(defaults, json.loads(global_row["value_json"]))
            if global_row
            else defaults
        )
        if scope_id is None:
            validate_config(global_value)
            return global_value, int(global_row["revision"]) if global_row else 0
        scope_row = next(
            (row for row in rows if row["scope_key"] == f"scope:{scope_id}"), None
        )
        override = json.loads(scope_row["value_json"]) if scope_row else {}
        return effective_config(global_value, override), int(
            scope_row["revision"]
        ) if scope_row else 0

    def save_settings(
        self,
        scope_id: int | None,
        value: Mapping[str, Any],
        *,
        expected_revision: int,
        now: int,
        updated_by: str,
        request_id: str | None = None,
        request_hash: str | None = None,
    ) -> int:
        """按 revision 乐观锁保存配置；群值必须是稀疏覆盖。"""

        key = "global" if scope_id is None else f"scope:{scope_id}"
        if (request_id is None) != (request_hash is None):
            raise StorageError("幂等请求编号和摘要必须同时提供。")
        endpoint = f"settings:{key}"
        with self.transaction() as db:
            if request_id is not None and request_hash is not None:
                previous = db.execute(
                    "SELECT request_hash,response_json FROM web_request_dedup WHERE actor_username=? AND endpoint=? AND request_id=?",
                    (updated_by, endpoint, request_id),
                ).fetchone()
                if previous is not None:
                    if previous["request_hash"] != request_hash:
                        raise StorageError("request_id 已被用于不同的请求内容。")
                    return int(json.loads(previous["response_json"])["revision"])
            row = db.execute(
                "SELECT revision FROM settings WHERE scope_key=?", (key,)
            ).fetchone()
            current_revision = int(row["revision"]) if row else 0
            if current_revision != expected_revision:
                raise StorageError(
                    f"配置版本冲突：期望 {expected_revision}，当前 {current_revision}。"
                )
            if scope_id is None:
                validate_config(value)
                saved = dict(value)
            else:
                if set(value) - SCOPE_OVERRIDABLE:
                    raise StorageError("群覆盖包含仅允许全局设置的字段。")
                if "access" in value and set(value["access"]) - {
                    "users",
                    "extra_bot_ids",
                }:
                    raise StorageError("群覆盖只能设置用户规则和补充机器人名单。")
                for section, fields in GLOBAL_ONLY_FIELDS.items():
                    if isinstance(value.get(section), Mapping) and (
                        set(value[section]) & fields
                    ):
                        raise StorageError(f"群覆盖不能设置 {section} 的全局资源参数。")
                defaults = default_config()
                merged = merge_sparse(defaults, value)
                validate_config(merged)
                saved = dict(value)
            revision = current_revision + 1
            db.execute(
                """INSERT INTO settings(scope_key,revision,schema_version,value_json,updated_at,updated_by)
                   VALUES(?,?,?,?,?,?) ON CONFLICT(scope_key) DO UPDATE SET
                   revision=excluded.revision,schema_version=excluded.schema_version,
                   value_json=excluded.value_json,updated_at=excluded.updated_at,updated_by=excluded.updated_by""",
                (
                    key,
                    revision,
                    self.schema_version,
                    json.dumps(saved, ensure_ascii=False, allow_nan=False),
                    now,
                    updated_by,
                ),
            )
            if request_id is not None and request_hash is not None:
                global_revision = revision
                if scope_id is not None:
                    global_row = db.execute(
                        "SELECT revision FROM settings WHERE scope_key='global'"
                    ).fetchone()
                    global_revision = int(global_row["revision"]) if global_row else 0
                db.execute(
                    """INSERT INTO web_request_dedup(actor_username,endpoint,request_id,request_hash,response_json,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    (
                        updated_by,
                        endpoint,
                        request_id,
                        request_hash,
                        json.dumps(
                            {
                                "revision": revision,
                                "global_revision": global_revision,
                            }
                        ),
                        now,
                    ),
                )
            return revision

    def get_settings_request_replay(
        self, scope_id: int | None, actor: str, request_id: str, request_hash: str
    ) -> dict[str, int] | None:
        """Return the original saved revisions, or reject a reused key with other content."""

        key = "global" if scope_id is None else f"scope:{scope_id}"
        endpoint = f"settings:{key}"
        with self._lock:
            row = (
                self._connection()
                .execute(
                    "SELECT request_hash,response_json FROM web_request_dedup WHERE actor_username=? AND endpoint=? AND request_id=?",
                    (actor, endpoint, request_id),
                )
                .fetchone()
            )
        if row is None:
            return None
        if row["request_hash"] != request_hash:
            raise StorageError("request_id 已被用于不同的请求内容。")
        result = json.loads(row["response_json"])
        return {
            "revision": int(result["revision"]),
            "global_revision": int(result["global_revision"]),
        }

    def ensure_current_period(
        self,
        scope_id: int,
        now: int,
        timezone: str,
        reset_time: str,
    ) -> sqlite3.Row:
        """创建当前周期，或在停机跨日后直接推进到当前周期。"""

        # 绝大多数调用时周期仍有效：先用只读查询返回，不为每条群消息开写事务。
        with self.read() as db:
            current = db.execute(
                "SELECT * FROM periods WHERE scope_id=? AND state='current'",
                (scope_id,),
            ).fetchone()
        if current and now < int(current["ends_at"]):
            return current
        zone = ZoneInfo(timezone)
        try:
            hour, minute = (int(part) for part in reset_time.split(":"))
        except (ValueError, AttributeError) as exc:
            raise StorageError("周期重置时刻格式无效。") from exc
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise StorageError("周期重置时刻超出范围。")
        current_local = datetime.fromtimestamp(now, UTC).astimezone(zone)
        boundary_date = current_local.date()
        start = _boundary(boundary_date, time(hour, minute), zone)
        if int(start.timestamp()) > now:
            boundary_date -= timedelta(days=1)
            start = _boundary(boundary_date, time(hour, minute), zone)
        end = _boundary(boundary_date + timedelta(days=1), time(hour, minute), zone)
        start_timestamp = int(start.timestamp())
        end_timestamp = int(end.timestamp())
        with self.transaction() as db:
            current = db.execute(
                "SELECT * FROM periods WHERE scope_id=? AND state='current'",
                (scope_id,),
            ).fetchone()
            if current and now < int(current["ends_at"]):
                return current
            if current:
                old_boundary = int(current["ends_at"])
                next_new_boundary = _next_boundary_after(
                    old_boundary, time(hour, minute), zone
                )
                if now < next_new_boundary:
                    start_timestamp = old_boundary
                    end_timestamp = next_new_boundary
                sequence = int(current["sequence"]) + 1
                db.execute(
                    "UPDATE periods SET state='closed' WHERE id=?", (current["id"],)
                )
                db.execute(
                    "UPDATE relationships SET state='ended',ended_at=?,end_reason='period_end' WHERE scope_id=? AND period_id=? AND state='active'",
                    (int(current["ends_at"]), scope_id, current["id"]),
                )
                db.execute(
                    "UPDATE gift_invites SET state='invalidated',finalized_at=?,reason='period_end' WHERE scope_id=? AND period_id=? AND state='pending'",
                    (now, scope_id, current["id"]),
                )
            else:
                sequence_row = db.execute(
                    "SELECT COALESCE(MAX(sequence),0)+1 AS next FROM periods WHERE scope_id=?",
                    (scope_id,),
                ).fetchone()
                sequence = int(sequence_row["next"])
            period_id = str(
                uuid.uuid5(_NAMESPACE, f"{scope_id}:{sequence}:{start_timestamp}")
            )
            db.execute(
                "INSERT INTO periods(id,scope_id,sequence,starts_at,ends_at,timezone,reset_time,state) VALUES(?,?,?,?,?,?,?,'current')",
                (
                    period_id,
                    scope_id,
                    sequence,
                    start_timestamp,
                    end_timestamp,
                    timezone,
                    reset_time,
                ),
            )
            return db.execute(
                "SELECT * FROM periods WHERE id=?", (period_id,)
            ).fetchone()

    def create_relationship(
        self,
        *,
        scope_id: int,
        period_id: str,
        mode: str,
        owner_id: str,
        subject_kind: str,
        subject_id: str,
        snapshot_id: str,
        capacity: int,
        now: int,
        slot_kind: str = "normal",
        ignore_capacity: bool = False,
    ) -> str:
        """在当前事务中统一检查容量、自配偶和 subject 唯一归属。"""

        if (
            mode not in {"wife", "husband", "member"}
            or capacity < 1
            or slot_kind not in {"normal", "steal", "designated"}
        ):
            raise StorageError("玩法或持有容量无效。")
        if slot_kind == "designated" and mode == "member":
            raise StorageError("群友玩法不支持指定槽位。")
        if ignore_capacity and (mode != "wife" or slot_kind != "normal"):
            raise StorageError("只有管理员设置的普通老婆关系可绕过容量。")
        if mode == "member":
            if subject_kind != "member" or owner_id == subject_id:
                raise StorageError("群友关系类型无效，禁止娶自己。")
        elif subject_kind != "character":
            raise StorageError("角色玩法只能持有角色对象。")
        connection = self._connection()
        if not connection.in_transaction:
            raise StorageError("关系创建必须包含在调用方的写事务中。")
        period = connection.execute(
            "SELECT 1 FROM periods WHERE id=? AND scope_id=? AND state='current'",
            (period_id, scope_id),
        ).fetchone()
        if period is None:
            raise StorageError("不能在非当前周期中创建关系。")
        snapshot = connection.execute(
            "SELECT subject_kind,subject_id FROM subject_snapshots WHERE id=?",
            (snapshot_id,),
        ).fetchone()
        if (
            snapshot is None
            or snapshot["subject_kind"] != subject_kind
            or snapshot["subject_id"] != subject_id
        ):
            raise StorageError("关系对象与不可变快照不匹配。")
        count = connection.execute(
            # 0.2.0 起所有来源共用持有上限；slot_kind 只表示保护类别。
            "SELECT COUNT(*) AS amount FROM relationships WHERE scope_id=? AND period_id=? AND mode=? AND owner_id=? AND state='active'",
            (scope_id, period_id, mode, owner_id),
        ).fetchone()["amount"]
        if int(count) >= capacity and not ignore_capacity:
            raise StorageError("持有名额已满。")
        relation_id = str(uuid.uuid4())
        connection.execute(
            """INSERT INTO relationships(id,scope_id,period_id,mode,owner_id,subject_kind,subject_id,snapshot_id,state,acquired_at,slot_kind)
               VALUES(?,?,?,?,?,?,?,?, 'active',?,?)""",
            (
                relation_id,
                scope_id,
                period_id,
                mode,
                owner_id,
                subject_kind,
                subject_id,
                snapshot_id,
                now,
                slot_kind,
            ),
        )
        if subject_kind == "character":
            # 图鉴记录“曾经拥有过”的角色；转移得到的角色同样计入。
            connection.execute(
                """INSERT INTO collection_entries(scope_id,owner_id,mode,character_id,times,first_at,last_at)
                   VALUES(?,?,?,?,1,?,?) ON CONFLICT(scope_id,owner_id,mode,character_id)
                   DO UPDATE SET times=times+1,last_at=excluded.last_at""",
                (scope_id, owner_id, mode, subject_id, now, now),
            )
        return relation_id

    @property
    def schema_version(self) -> int:
        """插件支持的最新数据库迁移版本。"""

        return self.migrator.latest

    def accepts_migration_chain(self, applied: list[dict[str, Any]]) -> bool:
        """识别备份或导入文件里的迁移记录，用于恢复预检。"""

        return self.migrator.accepts(applied)

    def _migrate(self) -> None:
        self.migrator.migrate(self._connection(), self._backup_before_migration)

    def _backup_before_migration(self, current: int) -> None:
        """升级前复制一份完整数据库，迁移失败或需回退时可在管理页恢复。"""

        backup_dir = self.database_path.parent / "backups"
        backup_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
        target = backup_dir / f"pre-migration-v{current}-{stamp}.sqlite3"
        destination = sqlite3.connect(target)
        try:
            self._connection().backup(destination)
        finally:
            destination.close()

    def _connection(self) -> sqlite3.Connection:
        if self.connection is None:
            raise StorageError("SQLite 尚未打开。")
        return self.connection


def _boundary(day: date, reset_at: time, zone: ZoneInfo) -> datetime:
    """解决夏令时：重复时刻取第一次，缺失时刻向前找首个有效分钟。"""

    naive = datetime.combine(day, reset_at)
    for offset in range(181):
        candidate = naive + timedelta(minutes=offset)
        aware = candidate.replace(tzinfo=zone, fold=0)
        round_trip = aware.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
        if round_trip == candidate:
            return aware
    raise StorageError(f"无法解析时区 {zone.key} 的周期边界。")


def _next_boundary_after(timestamp: int, reset_at: time, zone: ZoneInfo) -> int:
    """Return the first new-schedule boundary strictly after an existing period end."""

    local_day = datetime.fromtimestamp(timestamp, UTC).astimezone(zone).date()
    candidate = _boundary(local_day, reset_at, zone)
    while int(candidate.timestamp()) <= timestamp:
        local_day += timedelta(days=1)
        candidate = _boundary(local_day, reset_at, zone)
    return int(candidate.timestamp())


def _scope_by_account(
    db: sqlite3.Connection, self_id: str, group_id: str
) -> int | None:
    """同一机器人号、同一个群里仍在使用的作用域。"""

    row = db.execute(
        """SELECT id FROM scopes WHERE self_id=? AND group_id=? AND merged_into IS NULL
           ORDER BY id DESC LIMIT 1""",
        (self_id, group_id),
    ).fetchone()
    return int(row["id"]) if row else None
