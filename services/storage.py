"""SQLite 迁移、作用域配置、周期推进与关系不变量入口。"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import sqlite3
import threading
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..models.errors import ConfigurationError, StorageError
from ..models.scope import Scope
from .config_upgrade import (
    LEGACY_MESSAGES,
    SUPERSEDED_MESSAGES,
    convert_quotes,
    is_legacy,
    refresh_superseded_messages,
    refresh_superseded_values,
    upgrade_config,
)
from .message_merge import PATH_LABELS, merge_messages
from .settings import (
    GLOBAL_ONLY_FIELDS,
    SCOPE_OVERRIDABLE,
    default_config,
    effective_config,
    merge_sparse,
    validate_config,
)

_SCHEMA_VERSION = 23
_LOCAL_MIGRATION_CHECKSUMS = (
    "7c44e263ca99da770dd7d61d0aaa0cf5a5e879f1869d0a44dffc458db7e829d2",
    "bea912981c68fffc7c18e220f0b941441a2a390b606418e4ae27f0c5afeed4c6",
    "a939983fc85a3e652fe573ef935e5b342204724174290ad22409ace8f1ec24a7",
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
                    _SCHEMA_VERSION,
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

    def accepts_migration_chain(self, applied: list[dict[str, Any]]) -> bool:
        """识别远端或已发布本地分支的完整迁移链，用于恢复预检。"""
        files = sorted(self.schema_path.glob("[0-9][0-9][0-9]_*.sql"))
        expected = [
            {"version": version, "sha256": set(_checksum_variants(path))}
            for version, path in enumerate(files, 1)
        ]
        if not 8 <= len(applied) <= _SCHEMA_VERSION:
            return False
        if (
            len(applied) <= 11
            and applied[8:]
            and applied[8]["sha256"] == _LOCAL_MIGRATION_CHECKSUMS[0]
        ):
            expected = expected[:8] + [
                {"version": version, "sha256": {checksum}}
                for version, checksum in enumerate(_LOCAL_MIGRATION_CHECKSUMS, 9)
            ]
        return len(applied) <= len(expected) and all(
            item["version"] == want["version"] and item["sha256"] in want["sha256"]
            for item, want in zip(applied, expected, strict=False)
        )

    def _migrate(self) -> None:
        connection = self._connection()
        migration_dir = self.schema_path
        migration_files = [
            migration_dir / "001_initial.sql",
            migration_dir / "002_catalog_packs.sql",
            migration_dir / "003_web_request_dedup.sql",
            migration_dir / "004_catalog_admin.sql",
            migration_dir / "005_admin_correction_preflights.sql",
            migration_dir / "006_period_resets.sql",
            migration_dir / "007_steal_slots.sql",
            migration_dir / "008_catalog_sync.sql",
            migration_dir / "009_admin_set_wife.sql",
            migration_dir / "010_designated_slots.sql",
            migration_dir / "011_activity_days.sql",
            migration_dir / "012_message_templates.sql",
            migration_dir / "013_relationship_sources.sql",
            migration_dir / "014_v2_settings_collection.sql",
            migration_dir / "015_split_intimacy_rank.sql",
            migration_dir / "016_cleanup_and_decay.sql",
            migration_dir / "017_remove_redraw_credits.sql",
            migration_dir / "018_sentiment_daily.sql",
            migration_dir / "019_scope_identity.sql",
            migration_dir / "020_refresh_defaults.sql",
            migration_dir / "021_refresh_defaults.sql",
            migration_dir / "022_message_merge.sql",
            migration_dir / "023_quote_default.sql",
        ]
        # 需要在 SQL 之后、同一事务内执行的 Python 数据迁移。
        hooks = {
            14: _upgrade_settings_v2,
            17: _upgrade_v17,
            19: _upgrade_v19,
            20: _upgrade_v20,
            21: _upgrade_v20,
            22: _upgrade_v22,
            23: _upgrade_v23,
        }
        variants = [_checksum_variants(path) for path in migration_files]
        # 新库记录 LF 版本；校验时同时接受 CRLF 检出得到的旧记录。
        checksums = [lf for lf, _crlf in variants]
        try:
            has_migrations = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if has_migrations:
                versions = connection.execute(
                    "SELECT version FROM schema_migrations ORDER BY version"
                ).fetchall()
                current = max((int(row["version"]) for row in versions), default=0)
            else:
                current = 0
            if current > _SCHEMA_VERSION:
                raise StorageError(
                    f"数据库版本 {current} 高于插件支持版本 {_SCHEMA_VERSION}。"
                )
            applied = (
                {
                    int(row["version"]): row["checksum"]
                    for row in connection.execute(
                        "SELECT version,checksum FROM schema_migrations"
                    ).fetchall()
                }
                if has_migrations
                else {}
            )
            if applied.get(9) == _LOCAL_MIGRATION_CHECKSUMS[0]:
                # 兼容已发布的本地分支：9～11 顺延，保留其数据与已执行的迁移。
                if (
                    current > 11
                    or any(
                        applied.get(version) not in variants[version - 1]
                        for version in range(1, 9)
                    )
                    or any(
                        applied.get(version) != _LOCAL_MIGRATION_CHECKSUMS[version - 9]
                        for version in range(9, current + 1)
                    )
                ):
                    raise StorageError("本地分支迁移校验和无效，已保留原数据库。")
                connection.execute("BEGIN IMMEDIATE")
                for version in range(current, 8, -1):
                    connection.execute(
                        "UPDATE schema_migrations SET version=?,checksum=? WHERE version=?",
                        (version + 1, checksums[version], version),
                    )
                connection.execute(
                    "INSERT INTO schema_migrations(version,applied_at,checksum) VALUES(9,unixepoch(),?)",
                    (checksums[8],),
                )
                connection.execute("DROP INDEX uq_active_subject")
                connection.execute(
                    "CREATE UNIQUE INDEX uq_active_subject ON relationships(scope_id,period_id,mode,subject_id) WHERE state='active' AND slot_kind<>'designated' AND mode IN ('husband','member')"
                )
                connection.execute(
                    "CREATE UNIQUE INDEX uq_active_wife_owner_subject ON relationships(scope_id,period_id,owner_id,subject_id) WHERE state='active' AND mode='wife' AND slot_kind<>'designated'"
                )
                if connection.execute("PRAGMA foreign_key_check").fetchone():
                    raise StorageError("分支迁移的外键校验失败，已保留原数据库。")
                connection.commit()
                current += 1
                applied = {
                    int(row["version"]): row["checksum"]
                    for row in connection.execute(
                        "SELECT version,checksum FROM schema_migrations"
                    )
                }
            for version in range(1, current + 1):
                if (
                    version not in applied
                    or applied[version] not in variants[version - 1]
                ):
                    raise StorageError(f"数据库迁移 {version} 的校验和无效。")
            if 0 < current < _SCHEMA_VERSION:
                self._backup_before_migration(current)
            for version in range(current + 1, _SCHEMA_VERSION + 1):
                migration = migration_files[version - 1].read_text(encoding="utf-8")
                rebuild = version == 10
                hook = hooks.get(version)
                if rebuild:
                    # SQLite 重建被其他表引用的父表，FK 开关必须在 BEGIN 之前设置。
                    connection.execute("PRAGMA foreign_keys=OFF")
                script = (
                    "BEGIN IMMEDIATE;\n"
                    + migration
                    + f"\nINSERT INTO schema_migrations(version,applied_at,checksum) VALUES({version},unixepoch(),'{checksums[version - 1]}');\n"
                    + ("" if rebuild or hook else "COMMIT;")
                )
                if hook:
                    try:
                        connection.executescript(script)
                        hook(connection, current)
                        connection.commit()
                    finally:
                        if connection.in_transaction:
                            connection.rollback()
                    continue
                try:
                    connection.executescript(script)
                    if rebuild:
                        if connection.execute("PRAGMA foreign_key_check").fetchone():
                            raise StorageError(
                                "关系槽位迁移的外键校验失败，已保留原数据。"
                            )
                        connection.commit()
                finally:
                    if rebuild:
                        if connection.in_transaction:
                            connection.rollback()
                        connection.execute("PRAGMA foreign_keys=ON")
        except Exception as exc:
            if connection.in_transaction:
                connection.rollback()
            if isinstance(exc, StorageError):
                raise
            raise StorageError(f"SQLite 迁移失败：{exc}") from exc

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


def _checksum_variants(path: Path) -> tuple[str, str]:
    """迁移文件按 LF 与 CRLF 两种换行计算的校验和。

    Windows 检出可能把换行改成 CRLF，已发布实例记录的是 LF 版本。
    """

    data = path.read_bytes().replace(b"\r\n", b"\n")
    return (
        hashlib.sha256(data).hexdigest(),
        hashlib.sha256(data.replace(b"\n", b"\r\n")).hexdigest(),
    )


def _upgrade_v17(connection: sqlite3.Connection, _from_version: int) -> None:
    """未用的补抽资格折算为返还次数后删表；刷新已保存配置里的文案。

    已保存配置里删除废弃文案，仍是旧默认值的文案换成当前默认值。
    """

    if connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='redraw_credits'"
    ).fetchone():
        connection.execute(
            """UPDATE daily_counters SET normal_draws=MAX(0,normal_draws-(
                 SELECT COUNT(*) FROM redraw_credits c WHERE c.state='available'
                 AND c.scope_id=daily_counters.scope_id AND c.period_id=daily_counters.period_id
                 AND c.mode=daily_counters.mode AND c.user_id=daily_counters.user_id))"""
        )
        connection.execute("DROP TABLE redraw_credits")
    for row in connection.execute(
        "SELECT scope_key,value_json FROM settings"
    ).fetchall():
        value = json.loads(row["value_json"])
        if refresh_superseded_messages(value):
            connection.execute(
                "UPDATE settings SET value_json=? WHERE scope_key=?",
                (json.dumps(value, ensure_ascii=False), row["scope_key"]),
            )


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


def merge_duplicate_scopes(connection: sqlite3.Connection) -> list[tuple[int, int]]:
    """把同一机器人号、同一个群的多个作用域合并到最近活跃的那个。

    只合并长期累积的数据：亲密度与图鉴次数相加，活跃度记录取并集；按周期计的
    关系、次数和操作记录留在旧作用域作为历史，随历史清理删除。旧作用域的群级
    配置在目标没有群级配置时转给目标。返回 (旧, 新) 列表。
    """

    groups = connection.execute(
        """SELECT self_id, group_id FROM scopes WHERE merged_into IS NULL
           GROUP BY self_id, group_id HAVING COUNT(*) > 1"""
    ).fetchall()
    merged: list[tuple[int, int]] = []
    for group in groups:
        rows = connection.execute(
            """SELECT s.id, COALESCE((SELECT MAX(p.observed_at) FROM processed_events p
                                      WHERE p.scope_id=s.id), s.created_at) AS seen
               FROM scopes s
               WHERE s.self_id=? AND s.group_id=? AND s.merged_into IS NULL
               ORDER BY seen DESC, s.id DESC""",
            (group["self_id"], group["group_id"]),
        ).fetchall()
        target = int(rows[0]["id"])
        for row in rows[1:]:
            _merge_scope_data(connection, int(row["id"]), target)
            merged.append((int(row["id"]), target))
    return merged


def _merge_scope_data(connection: sqlite3.Connection, source: int, target: int) -> None:
    connection.execute(
        """INSERT INTO intimacy_edges(scope_id,source_id,target_id,score,updated_at)
           SELECT ?,source_id,target_id,score,updated_at FROM intimacy_edges WHERE scope_id=?
           ON CONFLICT(scope_id,source_id,target_id) DO UPDATE SET
             score=intimacy_edges.score+excluded.score,
             updated_at=MAX(intimacy_edges.updated_at,excluded.updated_at)""",
        (target, source),
    )
    connection.execute(
        """INSERT INTO collection_entries(scope_id,owner_id,mode,character_id,times,first_at,last_at)
           SELECT ?,owner_id,mode,character_id,times,first_at,last_at
           FROM collection_entries WHERE scope_id=?
           ON CONFLICT(scope_id,owner_id,mode,character_id) DO UPDATE SET
             times=collection_entries.times+excluded.times,
             first_at=MIN(collection_entries.first_at,excluded.first_at),
             last_at=MAX(collection_entries.last_at,excluded.last_at)""",
        (target, source),
    )
    connection.execute(
        """INSERT INTO activity_seconds(scope_id,user_id,observed_second,message_count)
           SELECT ?,user_id,observed_second,message_count FROM activity_seconds WHERE scope_id=?
           ON CONFLICT(scope_id,user_id,observed_second) DO UPDATE SET
             message_count=activity_seconds.message_count+excluded.message_count""",
        (target, source),
    )
    connection.execute(
        """INSERT OR IGNORE INTO activity_pokes(scope_id,user_id,observed_second)
           SELECT ?,user_id,observed_second FROM activity_pokes WHERE scope_id=?""",
        (target, source),
    )
    for table in (
        "intimacy_edges",
        "collection_entries",
        "activity_seconds",
        "activity_pokes",
    ):
        connection.execute(f"DELETE FROM {table} WHERE scope_id=?", (source,))
    if not connection.execute(
        "SELECT 1 FROM settings WHERE scope_key=?", (f"scope:{target}",)
    ).fetchone():
        connection.execute(
            "UPDATE settings SET scope_key=? WHERE scope_key=?",
            (f"scope:{target}", f"scope:{source}"),
        )
    connection.execute("UPDATE scopes SET merged_into=? WHERE id=?", (target, source))


def _upgrade_v19(connection: sqlite3.Connection, _from_version: int) -> None:
    """迁移 019：合并平台适配器改名前后留下的重复作用域。"""

    merge_duplicate_scopes(connection)


def _upgrade_v20(connection: sqlite3.Connection, _from_version: int) -> None:
    """迁移 020：已保存配置里仍是旧默认值的文案与参数换成当前默认值。"""

    for row in connection.execute(
        "SELECT scope_key,value_json FROM settings"
    ).fetchall():
        value = json.loads(row["value_json"])
        messages = refresh_superseded_messages(value)
        values = refresh_superseded_values(value)
        if messages or values:
            connection.execute(
                "UPDATE settings SET value_json=? WHERE scope_key=?",
                (json.dumps(value, ensure_ascii=False), row["scope_key"]),
            )


def _upgrade_v22(connection: sqlite3.Connection, from_version: int) -> None:
    """迁移 022：合并、拆分回复文案条目，并写一份升级报告给管理员。"""

    history = {"legacy": LEGACY_MESSAGES, "superseded": SUPERSEDED_MESSAGES}
    report: dict[str, list[str]] = {}
    for row in connection.execute(
        "SELECT scope_key,value_json FROM settings"
    ).fetchall():
        value = json.loads(row["value_json"])
        before = json.dumps(value, ensure_ascii=False, sort_keys=True)
        notes = merge_messages(value, history, PATH_LABELS)
        notes += _drop_invalid_merged_texts(value)
        if json.dumps(value, ensure_ascii=False, sort_keys=True) != before:
            connection.execute(
                "UPDATE settings SET value_json=? WHERE scope_key=?",
                (json.dumps(value, ensure_ascii=False), row["scope_key"]),
            )
        if notes:
            report[row["scope_key"]] = notes
    if from_version and report:
        connection.execute(
            "INSERT INTO migration_reports(id,source,from_version,to_version,report_json,created_at) VALUES(?,?,?,?,?,unixepoch())",
            (
                str(uuid.uuid4()),
                "database",
                from_version,
                _SCHEMA_VERSION,
                json.dumps({"settings": report}, ensure_ascii=False),
            ),
        )


def _upgrade_v23(connection: sqlite3.Connection, from_version: int) -> None:
    """迁移 023：引用改为全局默认加单条 default / on / off，写升级报告。"""

    rows = connection.execute(
        "SELECT scope_key,value_json FROM settings ORDER BY scope_key<>'global'"
    ).fetchall()
    report: dict[str, list[str]] = {}
    global_default: bool | None = None
    for row in rows:
        value = json.loads(row["value_json"])
        if row["scope_key"] == "global":
            global_default, notes = convert_quotes(value)
        else:
            _default, notes = convert_quotes(value, bool(global_default))
        connection.execute(
            "UPDATE settings SET value_json=? WHERE scope_key=?",
            (json.dumps(value, ensure_ascii=False), row["scope_key"]),
        )
        if notes:
            report[row["scope_key"]] = notes
    if from_version and report:
        connection.execute(
            "INSERT INTO migration_reports(id,source,from_version,to_version,report_json,created_at) VALUES(?,?,?,?,?,unixepoch())",
            (
                str(uuid.uuid4()),
                "database",
                from_version,
                _SCHEMA_VERSION,
                json.dumps({"settings": report}, ensure_ascii=False),
            ),
        )


def _drop_invalid_merged_texts(value: dict[str, Any]) -> list[str]:
    """合并后的自定义文案若用了新条目不支持的变量，改回默认文案并说明。"""

    notes: list[str] = []
    for _attempt in range(len(PATH_LABELS)):
        try:
            # 引用开关的类型在迁移 023 才转换，这里按转换后的样子校验。
            candidate = copy.deepcopy(value)
            convert_quotes(candidate, False)
            validate_config(merge_sparse(default_config(), candidate))
            return notes
        except ConfigurationError as exc:
            match = re.search(r"messages\.(results|errors)\.([a-z_]+)", str(exc))
            entries = (
                (value.get("messages") or {}).get(match.group(1)) if match else None
            )
            if (
                not match
                or not isinstance(entries, dict)
                or match.group(2) not in entries
            ):
                raise
            entry = entries[match.group(2)]
            for field in ("text", "alternatives"):
                if isinstance(entry, dict):
                    entry.pop(field, None)
            path = f"{match.group(1)}.{match.group(2)}"
            notes.append(
                f"{PATH_LABELS.get(path, path)}：合并来的自定义文案无法使用（{exc}），已改回默认文案。"
            )
    return notes


def _upgrade_settings_v2(connection: sqlite3.Connection, from_version: int) -> None:
    """迁移 014：把 schema 1 的全局设置与群级覆盖转换为 schema 2 并记录报告。"""

    report: dict[str, list[str]] = {}
    rows = connection.execute("SELECT scope_key,value_json FROM settings").fetchall()
    for row in rows:
        value = json.loads(row["value_json"])
        if not is_legacy(value):
            continue
        sparse = row["scope_key"] != "global"
        upgraded, notes = upgrade_config(value, sparse=sparse)
        merged = merge_sparse(default_config(), upgraded)
        validate_config(merged)
        connection.execute(
            "UPDATE settings SET value_json=?,schema_version=? WHERE scope_key=?",
            (
                json.dumps(upgraded, ensure_ascii=False, allow_nan=False),
                _SCHEMA_VERSION,
                row["scope_key"],
            ),
        )
        report[row["scope_key"]] = notes
    if from_version:
        connection.execute(
            "INSERT INTO migration_reports(id,source,from_version,to_version,report_json,created_at) VALUES(?,?,?,?,?,unixepoch())",
            (
                str(uuid.uuid4()),
                "database",
                from_version,
                _SCHEMA_VERSION,
                json.dumps({"settings": report}, ensure_ascii=False),
            ),
        )
