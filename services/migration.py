"""版本迁移：查看迁移报告，以及把单独的数据库文件导入并迁移到当前版本。

完整备份 ZIP 继续使用“完整恢复”；这里处理单独的 SQLite 文件，例如升级前自动
生成的 `backups/pre-migration-*.sqlite3` 或旧版本的 `state.sqlite3`。
"""

from __future__ import annotations

import json
import re
import shutil
import sqlite3
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..models.errors import InvalidInputError, StorageError
from .plans import (
    After,
    AuditEntry,
    PlanContext,
    PlanDraft,
    PlanKind,
    PlanOutcome,
    change,
    summarize,
)
from .schema import BASELINE_VERSION
from .storage import SQLiteStorage

_PLAN_TTL_SECONDS = 1800
_BACKUP_NAME = re.compile(r"pre-(?:migration|import)-[\w.-]+\.sqlite3")

_COUNT_QUERIES = {
    "scopes": "SELECT COUNT(*) FROM scopes",
    "active_relationships": "SELECT COUNT(*) FROM relationships WHERE state='active'",
    "characters": "SELECT COUNT(*) FROM characters WHERE deleted_at IS NULL",
}


class MigrationService:
    def __init__(self, storage: SQLiteStorage) -> None:
        self.storage = storage
        self.backup_dir = storage.database_path.parent / "backups"

    def plan_kinds(self, after_import: After) -> list[PlanKind]:
        return [
            PlanKind(
                "backup.import_database",
                self.prepare,
                run=self.commit,
                after=after_import,
            )
        ]

    def overview(self) -> dict[str, Any]:
        with self.storage.read() as db:
            rows = db.execute(
                "SELECT id,source,from_version,to_version,report_json,created_at FROM migration_reports ORDER BY created_at DESC LIMIT 20"
            ).fetchall()
        backups = []
        if self.backup_dir.is_dir():
            for path in sorted(self.backup_dir.glob("pre-*.sqlite3"), reverse=True):
                if _BACKUP_NAME.fullmatch(path.name):
                    stat = path.stat()
                    backups.append(
                        {
                            "name": path.name,
                            "bytes": stat.st_size,
                            "created_at": int(stat.st_mtime),
                        }
                    )
        return {
            "reports": [
                {
                    "id": row["id"],
                    "source": row["source"],
                    "from_version": row["from_version"],
                    "to_version": row["to_version"],
                    "report": json.loads(row["report_json"]),
                    "created_at": row["created_at"],
                }
                for row in rows
            ],
            "backups": backups,
        }

    def prepare(self, context: PlanContext, params: Mapping[str, Any]) -> PlanDraft:
        """复制来源到暂存区并检查；不修改当前数据。"""

        backup_name = params.get("backup")
        if (context.upload is None) == (backup_name is None):
            raise InvalidInputError("请上传数据库文件或选择一个升级前备份。")
        if context.upload is not None:
            source = context.upload
        else:
            if not isinstance(backup_name, str) or not _BACKUP_NAME.fullmatch(
                backup_name
            ):
                raise InvalidInputError("备份文件名无效。")
            source = self.backup_dir / backup_name
            if not source.is_file():
                raise InvalidInputError("所选备份不存在。")
        context.stage.mkdir(parents=True, exist_ok=False)
        staged = context.stage / "state.sqlite3"
        shutil.copyfile(source, staged)
        details = self._inspect(staged)
        with self.storage.read() as db:
            current = {
                key: int(db.execute(sql).fetchone()[0])
                for key, sql in _COUNT_QUERIES.items()
            }
        return PlanDraft(
            summary=summarize(
                "导入数据库文件",
                changes=[
                    change("群", current["scopes"], details["scopes"]),
                    change(
                        "当前关系",
                        current["active_relationships"],
                        details["active_relationships"],
                    ),
                    change("角色", current["characters"], details["characters"]),
                ],
                notes=[
                    f"数据库版本 v{details['version']}，导入后为 v{details['target_version']}。",
                    "会替换当前全部数据；导入前自动备份，失败时自动还原。",
                ],
            ),
            data=details,
            details=details,
            ttl=_PLAN_TTL_SECONDS,
        )

    def commit(
        self, context: PlanContext, plan: dict[str, Any], _choices: Mapping[str, Any]
    ) -> PlanOutcome:
        """备份当前数据库后替换为暂存库，并在重新打开时执行迁移；失败时还原。"""

        staged, now = context.stage / "state.sqlite3", context.now
        if not staged.is_file():
            raise StorageError("暂存的数据库文件已丢失，请重新选择。")
        live = self.storage.database_path
        stamp = datetime.fromtimestamp(now, UTC).strftime("%Y%m%d-%H%M%S")
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        backup = self.backup_dir / f"pre-import-{stamp}.sqlite3"
        aside = live.with_name(f"{live.name}.replaced-{context.plan_id}")
        with self.storage._lock:
            destination = sqlite3.connect(backup)
            try:
                self.storage._connection().backup(destination)
            finally:
                destination.close()
            self.storage.close()
            moved = False
            try:
                for suffix in ("-wal", "-shm"):
                    live.with_name(live.name + suffix).unlink(missing_ok=True)
                live.replace(aside)
                moved = True
                # 复制而不是移动：失败还原后仍可用同一计划重试。
                shutil.copyfile(staged, live)
                self.storage.open()
            except Exception as exc:
                self.storage.close()
                live.unlink(missing_ok=True)
                if moved:
                    aside.replace(live)
                self.storage.open()
                if isinstance(exc, StorageError):
                    raise
                raise StorageError(f"迁移失败，已恢复原数据：{exc}") from exc
            aside.unlink(missing_ok=True)
            report = (
                self.storage._connection()
                .execute(
                    "SELECT report_json FROM migration_reports ORDER BY created_at DESC LIMIT 1"
                )
                .fetchone()
            )
            result = {
                "restored": True,
                "backup": backup.name,
                "report": json.loads(report[0]) if report else None,
            }
            outcome = PlanOutcome(
                result,
                AuditEntry(
                    "database.import",
                    "database",
                    context.plan_id,
                    {"backup": backup.name},
                ),
            )
            with self.storage.transaction() as db:
                db.execute(
                    "INSERT INTO migration_reports(id,source,from_version,to_version,report_json,created_at) VALUES(?,?,?,?,?,?)",
                    (
                        str(uuid.uuid4()),
                        "manual_import",
                        int(plan["version"]),
                        int(plan["target_version"]),
                        json.dumps(
                            {"actor": context.actor, "backup": backup.name},
                            ensure_ascii=False,
                        ),
                        now,
                    ),
                )
                # 导入的库里残留的旧计划不能再提交。
                db.execute("DELETE FROM plans")
                context.finish(db, outcome)
        return outcome

    def _inspect(self, path: Path) -> dict[str, Any]:
        # 备份由 WAL 库复制而来，文件头仍标记 WAL；静态副本没有 -shm，只读打开会失败。
        # immutable 告诉 SQLite 文件不会被改动，跳过锁与共享内存。
        connection = sqlite3.connect(
            f"{path.resolve().as_uri()}?mode=ro&immutable=1", uri=True
        )
        connection.row_factory = sqlite3.Row
        try:
            check = connection.execute("PRAGMA integrity_check").fetchall()
            if len(check) != 1 or check[0][0] != "ok":
                raise InvalidInputError("数据库完整性检查未通过。")
            has_table = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if not has_table:
                raise InvalidInputError("这不是今日姻缘的数据库文件。")
            applied = [
                {"version": int(row["version"]), "sha256": row["checksum"]}
                for row in connection.execute(
                    "SELECT version,checksum FROM schema_migrations ORDER BY version"
                )
            ]
            if applied and applied[-1]["version"] < BASELINE_VERSION:
                raise InvalidInputError(
                    "这个数据库来自 0.4.0 之前的版本：请先用 0.5.1 打开它完成升级，再导入。"
                )
            if not self.storage.accepts_migration_chain(applied):
                raise InvalidInputError(
                    "数据库迁移记录无法识别，可能来自更新或未知的版本。"
                )

            def count(sql: str) -> int:
                return int(connection.execute(sql).fetchone()[0])

            return {
                "version": applied[-1]["version"],
                "target_version": self.storage.schema_version,
                **{key: count(sql) for key, sql in _COUNT_QUERIES.items()},
            }
        except sqlite3.DatabaseError as exc:
            raise InvalidInputError(f"无法读取数据库文件：{exc}") from exc
        finally:
            connection.close()
