"""角色包导出、完整备份与完整恢复。"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import time
import uuid
import zipfile
import zlib
from collections.abc import Mapping
from pathlib import Path, PurePosixPath
from typing import Any

from ..models.errors import InvalidInputError, StorageError
from . import backup_archive
from .backup_store import BackupStore
from .migration import check_database, open_copy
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
from .storage import SQLiteStorage

_RESTORE_PLAN_TTL_SECONDS = 86400
_SCOPE_KEYS = ("platform_id", "self_id", "group_id", "umo")


class MaintenanceService:
    def __init__(self, storage: SQLiteStorage, data_root: Path) -> None:
        self.storage = storage
        self.data_root = data_root
        self.jobs_root = data_root / "jobs"
        self.backups_root = data_root / "backups"
        self.store = BackupStore(self.backups_root)
        self.media_root = data_root / "media"

    def plan_kinds(self, after_restore: After) -> list[PlanKind]:
        return [
            PlanKind("catalog.export", self.prepare_export, run=self.create_export),
            PlanKind("backup.create", self.prepare_backup, run=self.create_backup),
            PlanKind(
                "backup.restore",
                self.prepare_restore,
                run=self.commit_restore,
                after=after_restore,
            ),
        ]

    def prepare_export(
        self, _context: PlanContext, params: Mapping[str, Any]
    ) -> PlanDraft:
        pool_ids = params.get("pool_ids")
        if (
            not isinstance(pool_ids, list)
            or not 1 <= len(pool_ids) <= 500
            or any(not isinstance(item, str) for item in pool_ids)
        ):
            raise ValueError("请选择 1 到 500 个角色池。")
        if len(set(pool_ids)) != len(pool_ids):
            raise ValueError("角色池不能重复。")
        marks = ",".join("?" for _ in pool_ids)
        with self.storage.read() as db:
            pools = db.execute(
                f"""SELECT p.id,p.name,COUNT(c.id) AS characters FROM pools p
                    LEFT JOIN pool_members pm ON pm.pool_id=p.id
                    LEFT JOIN characters c ON c.id=pm.character_id AND c.deleted_at IS NULL
                    WHERE p.id IN ({marks}) AND p.deleted_at IS NULL GROUP BY p.id ORDER BY p.id""",
                pool_ids,
            ).fetchall()
        if len(pools) != len(pool_ids):
            raise ValueError("所选角色池不存在或已删除。")
        if not any(pool["characters"] for pool in pools):
            raise ValueError("所选角色池里没有角色。")
        return PlanDraft(
            summary=summarize(
                "导出角色包",
                subjects=[
                    {"role": "角色池", "id": pool["id"], "name": pool["name"]}
                    for pool in pools
                ],
            ),
            data={"pool_ids": pool_ids},
        )

    def create_export(
        self, context: PlanContext, data: dict[str, Any], _choices: Mapping[str, Any]
    ) -> PlanOutcome:
        artifact = self._build_role_pack(data["pool_ids"], context.now)
        return PlanOutcome(
            self._create_job("export", artifact, context.actor, context.now, data)
        )

    def prepare_backup(
        self, _context: PlanContext, _params: Mapping[str, Any]
    ) -> PlanDraft:
        with self.storage.read() as db:
            media = db.execute(
                "SELECT COUNT(*),COALESCE(SUM(byte_size),0) FROM media_blobs"
            ).fetchone()
        return PlanDraft(
            summary=summarize(
                "创建完整备份",
                notes=[f"包含数据库与 {media[0]} 张图片（{media[1]} 字节）。"],
            ),
            data={},
        )

    def create_backup(
        self, context: PlanContext, _data: dict[str, Any], _choices: Mapping[str, Any]
    ) -> PlanOutcome:
        """生成后立即按恢复的全部步骤校验一遍，当场给出能否恢复的结论。"""

        artifact = self._build_backup(context.now)
        self.backups_root.mkdir(parents=True, exist_ok=True)
        target = self.backups_root / f"{context.now}-{context.plan_id}.zip"
        artifact.replace(target)
        self.store.prune(self._keep_count())
        check = self.check_backup(target.name, context.now)
        return PlanOutcome(
            {"name": target.name, "bytes": target.stat().st_size, "check": check}
        )

    def check_backup(self, name: str, now: int) -> dict[str, Any]:
        """把备份完整解包到临时目录并检查数据库与图片，不影响当前数据。"""

        source = self.store.path(name)
        if source is None:
            raise ValueError("备份不存在或已被清理。")
        staging = self.data_root / "staging" / "incoming"
        staging.mkdir(parents=True, exist_ok=True)
        problem = ""
        with tempfile.TemporaryDirectory(prefix="check-", dir=staging) as temp:
            try:
                if source.suffix == ".zip":
                    self._stage_restore(source, Path(temp) / "stage")
                else:
                    check_database(source)
            except (ValueError, OSError) as exc:
                problem = str(exc) or type(exc).__name__
            except sqlite3.DatabaseError:
                problem = "数据库文件已损坏。"
        check = {"ok": not problem, "problem": problem, "checked_at": now}
        self.store.record(name, check)
        return check

    def _stage_restore(
        self, source: Path, stage: Path
    ) -> tuple[dict[str, Any], list[str], dict[str, Any]]:
        """按恢复限额解包并检查备份；创建后的校验与真正恢复走同一段代码。"""

        limits = self.storage.get_settings()[0]["resources"]
        size = source.stat().st_size
        if not size:
            raise ValueError("备份文件为空。")
        if size > int(limits["restore_max_bytes"]):
            raise ValueError(
                f"备份有 {size / 1048576:.0f} MB，超过“备份恢复大小上限”，请先在“玩法 → 运行与存储”中调高。"
            )
        stage.mkdir(parents=True, exist_ok=False)
        try:
            manifest, names = backup_archive.stage_backup(
                source,
                stage,
                max_entries=int(limits["restore_max_entries"]),
                max_expanded=int(limits["restore_max_expanded_bytes"]),
            )
        except (zipfile.BadZipFile, zlib.error) as exc:
            raise ValueError("备份压缩包已损坏。") from exc
        return (
            manifest,
            names,
            self._inspect_database(stage / "database.sqlite3", manifest),
        )

    def _keep_count(self) -> int:
        config, _revision = self.storage.get_settings()
        return int(config["resources"]["backup_keep_count"])

    def get_artifact(self, job_id: str, *, actor: str) -> tuple[Path, str] | None:
        with self.storage.read() as db:
            row = db.execute(
                "SELECT kind,state,actor,expires_at,staged_manifest_hash FROM maintenance_jobs WHERE id=?",
                (job_id,),
            ).fetchone()
        if (
            row is None
            or row["actor"] != actor
            or row["kind"] != "export"
            or row["state"] != "completed"
            or int(row["expires_at"]) < int(time.time())
        ):
            return None
        path = self.jobs_root / job_id / "artifact.zip"
        if (
            not path.is_file()
            or backup_archive.hash_file(path) != row["staged_manifest_hash"]
        ):
            raise StorageError("文件已丢失或内容损坏，请重新生成。")
        return path, f"{row['kind']}-{job_id}.zip"

    def prepare_restore(
        self, context: PlanContext, params: Mapping[str, Any]
    ) -> PlanDraft:
        source = context.upload or self.store.path(params.get("backup"))
        if source is None:
            raise ValueError("请选择完整备份 ZIP。")
        revision = self.storage.get_settings()[1]
        manifest, names, report = self._stage_restore(source, context.stage)
        with self.storage._lock:
            current_state_hash = self._current_state_hash_locked()
            current_scopes = [
                dict(row)
                for row in self.storage._connection().execute(
                    "SELECT id,platform_id,self_id,group_id,umo FROM scopes ORDER BY id"
                )
            ]
        source_scopes = report.pop("scopes")
        known = {_scope_identity(scope): scope for scope in current_scopes}
        mappings = [
            {
                "source": scope,
                "exact_match": known.get(_scope_identity(scope)),
                "requires_mapping": _scope_identity(scope) not in known,
            }
            for scope in source_scopes
        ]
        unmatched = sum(item["requires_mapping"] for item in mappings)
        invites = report["pending_invites_to_invalidate"]
        tables = report["tables"]
        return PlanDraft(
            summary=summarize(
                "恢复完整备份",
                changes=[
                    change("群", len(current_scopes), len(source_scopes)),
                    *(
                        change(label, self._count(table), tables[table])
                        for label, table in (
                            ("角色", "characters"),
                            ("关系记录", "relationships"),
                        )
                    ),
                ],
                notes=[
                    "会替换当前全部数据与图片；恢复前自动备份当前数据。",
                    *([f"{unmatched} 个群需要指定对应的当前群。"] if unmatched else []),
                    *([f"{invites} 个待处理赠送会作废。"] if invites else []),
                ],
            ),
            data={
                "files": manifest["files"],
                "database": report,
                "current_revision": revision,
                "current_state_hash": current_state_hash,
                "source_scopes": source_scopes,
                "current_scopes": current_scopes,
            },
            details={
                "files": names,
                "database": report,
                "backup_created_at": manifest["created_at"],
                "scope_mappings": mappings,
                "current_scopes": current_scopes,
            },
            ttl=_RESTORE_PLAN_TTL_SECONDS,
        )

    def _count(self, table: str) -> int:
        with self.storage.read() as db:
            return int(db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])

    def commit_restore(
        self, context: PlanContext, plan: dict[str, Any], choices: Mapping[str, Any]
    ) -> PlanOutcome:
        stage, now = context.stage, context.now
        for name, spec in plan["files"].items():
            staged_path = stage / backup_archive.safe_name(name)
            if (
                not staged_path.is_file()
                or staged_path.stat().st_size != int(spec["bytes"])
                or backup_archive.hash_file(staged_path) != spec["sha256"]
            ):
                raise StorageError("备份的暂存文件缺失或已变化，请重新选择备份。")
        targets = self._map_scopes(plan, choices.get("scope_mapping", {}))
        database_path = stage / "database.sqlite3"
        media_stage = stage / "media"
        old_database = self.data_root / f".restore-old-{context.plan_id}.sqlite3"
        old_media = self.data_root / f".restore-old-{context.plan_id}-media"
        live_database = self.storage.database_path
        moved_db = moved_media = False
        with self.storage._lock:
            if self._current_state_hash_locked() != plan["current_state_hash"]:
                raise StorageError("预检之后数据或图片有变化，请重新选择备份。")
            backup_file = self._build_backup(now)
            self.backups_root.mkdir(parents=True, exist_ok=True)
            automatic_backup = (
                self.backups_root / f"automatic-{now}-{context.plan_id}.zip"
            )
            backup_file.replace(automatic_backup)
            self.store.prune(self._keep_count())
            result = {
                "restored": True,
                "automatic_backup": automatic_backup.name,
                "database": plan["database"],
                "restored_at": now,
            }
            self._adapt_staged_database(
                database_path, targets, int(plan["current_revision"]), now
            )
            self.storage._connection().execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.storage.close()
            try:
                for suffix in ("-wal", "-shm"):
                    live_database.with_name(live_database.name + suffix).unlink(
                        missing_ok=True
                    )
                live_database.replace(old_database)
                moved_db = True
                if self.media_root.exists():
                    self.media_root.replace(old_media)
                    moved_media = True
                database_path.replace(live_database)
                if media_stage.exists():
                    media_stage.replace(self.media_root)
                self.storage.open()
                self._finalize_restored_state(now)
                outcome = PlanOutcome(
                    result,
                    AuditEntry("restore", "database", context.plan_id, result),
                )
                with self.storage.transaction() as db:
                    # 备份里残留的旧计划指向已不存在的状态，不能再提交。
                    db.execute("DELETE FROM plans")
                    context.finish(db, outcome)
            except Exception:
                self.storage.close()
                if live_database.exists():
                    live_database.unlink()
                if moved_db and old_database.exists():
                    old_database.replace(live_database)
                if self.media_root.exists() and moved_media:
                    shutil.rmtree(self.media_root, ignore_errors=True)
                if moved_media and old_media.exists():
                    old_media.replace(self.media_root)
                self.storage.open()
                raise
        old_database.unlink(missing_ok=True)
        shutil.rmtree(old_media, ignore_errors=True)
        return outcome

    @staticmethod
    def _map_scopes(plan: dict[str, Any], mapping: Any) -> dict[int, tuple[str, ...]]:
        """备份里的每个群对应到当前已知的群；没有指定时要求完全一致。"""

        sources = {int(scope["id"]): scope for scope in plan["source_scopes"]}
        if not isinstance(mapping, dict) or not set(mapping) <= {
            str(scope_id) for scope_id in sources
        }:
            raise ValueError("群对应关系包含备份中没有的群。")
        known = {_scope_identity(scope) for scope in plan["current_scopes"]}
        targets: dict[int, tuple[str, ...]] = {}
        for scope_id, source in sources.items():
            candidate = mapping.get(str(scope_id), source)
            if not isinstance(candidate, dict):
                raise InvalidInputError("群对应关系的目标必须是对象。")
            target = _scope_identity(candidate)
            if target not in known:
                raise ValueError(f"请为备份中的群 {source['group_id']} 指定当前的群。")
            targets[scope_id] = target
        if len({target[:3] for target in targets.values()}) != len(targets):
            raise ValueError("多个备份群不能对应到同一个当前群。")
        return targets

    @staticmethod
    def _adapt_staged_database(
        path: Path, targets: dict[int, tuple[str, ...]], current_revision: int, now: int
    ) -> None:
        staged = sqlite3.connect(path)
        try:
            staged.execute("PRAGMA foreign_keys=ON")
            staged.execute("BEGIN IMMEDIATE")
            staged.executemany(
                "UPDATE scopes SET platform_id=?,self_id=?,group_id=?,umo=? WHERE id=?",
                [(*target, scope_id) for scope_id, target in targets.items()],
            )
            staged.execute(
                "UPDATE gift_invites SET state='invalidated',finalized_at=?,reason='restore' WHERE state='pending'",
                (now,),
            )
            staged.execute(
                "UPDATE notification_outbox SET state='unknown',error_summary='restore canceled pending notification' WHERE state IN ('pending','sending')"
            )
            # 恢复是新配置版本；宿主同步失败时，重载仍须优先采用恢复后的配置。
            staged.execute(
                "UPDATE settings SET revision=MAX(revision, ?)+1 WHERE scope_key='global'",
                (current_revision,),
            )
            staged.commit()
            check = staged.execute("PRAGMA integrity_check").fetchall()
            if len(check) != 1 or check[0][0] != "ok":
                raise StorageError("恢复用的数据库未通过完整性检查。")
        finally:
            staged.close()

    def _build_role_pack(self, pool_ids: list[str], now: int) -> Path:
        rows: list[dict[str, Any]] = []
        members: dict[str, set[str]] = {pool_id: set() for pool_id in pool_ids}
        with self.storage.read() as db:
            pools = db.execute(
                f"SELECT id,name,mode FROM pools WHERE id IN ({','.join('?' for _ in pool_ids)}) AND deleted_at IS NULL ORDER BY id",
                pool_ids,
            ).fetchall()
            if len(pools) != len(pool_ids):
                raise ValueError("所选角色池不存在或已删除。")
            for row in db.execute(
                f"SELECT pool_id,character_id FROM pool_members WHERE pool_id IN ({','.join('?' for _ in pool_ids)})",
                pool_ids,
            ):
                members[row["pool_id"]].add(row["character_id"])
            role_ids = sorted(
                {character_id for values in members.values() for character_id in values}
            )
            if not role_ids:
                raise ValueError("所选角色池里没有角色。")
            chars = db.execute(
                f"SELECT id,name,aliases_json,gender,enabled,provenance_json FROM characters WHERE id IN ({','.join('?' for _ in role_ids)}) AND deleted_at IS NULL ORDER BY id",
                role_ids,
            ).fetchall()
            images = db.execute(
                f"SELECT ci.character_id,ci.media_hash,mb.relative_path,mb.mime_type,mb.byte_size,mb.width,mb.height FROM character_images ci JOIN media_blobs mb ON mb.hash=ci.media_hash WHERE ci.character_id IN ({','.join('?' for _ in role_ids)}) ORDER BY ci.character_id,ci.ordinal",
                role_ids,
            ).fetchall()
        image_rows: dict[str, list[dict[str, Any]]] = {
            role_id: [] for role_id in role_ids
        }
        blobs: dict[str, Path] = {}
        for image in images:
            ext = Path(image["relative_path"]).suffix.lower().lstrip(".") or "img"
            relative = f"images/{image['media_hash']}.{ext}"
            path = self.media_root / image["relative_path"]
            if (
                not path.is_file()
                or backup_archive.hash_file(path) != image["media_hash"]
            ):
                raise StorageError(
                    f"图片 {image['media_hash'][:12]} 丢失或损坏，请重新上传后再导出。"
                )
            blobs[relative] = path
            image_rows[image["character_id"]].append(
                {
                    "path": relative,
                    "sha256": image["media_hash"],
                    "bytes": image["byte_size"],
                    "width": image["width"],
                    "height": image["height"],
                    "mime_type": image["mime_type"],
                }
            )
        for row in chars:
            provenance = json.loads(row["provenance_json"])
            character = {
                key: value
                for key, value in provenance.items()
                if key not in {"import_pack", "import_image_sources"}
            }
            character.update(
                {
                    "id": row["id"],
                    "name": row["name"],
                    "aliases": json.loads(row["aliases_json"]),
                    "gender": row["gender"],
                    "enabled": bool(row["enabled"]),
                    "pool_ids": sorted(
                        pool_id
                        for pool_id, values in members.items()
                        if row["id"] in values
                    ),
                    "images": image_rows[row["id"]],
                }
            )
            rows.append(character)
        manifest = {
            "schema_version": 1,
            "pack_id": f"export-{uuid.uuid4().hex[:12]}",
            "pack_version": str(now),
            "pools": [
                {"id": row["id"], "name": row["name"], "mode": row["mode"]}
                for row in pools
            ],
            "characters": rows,
        }
        path = self._temporary_artifact("role-pack-")
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "manifest.json",
                json.dumps(manifest, ensure_ascii=False, separators=(",", ":")),
            )
            for relative, blob in blobs.items():
                archive.write(blob, relative)
        return path

    def _current_state_hash_locked(self) -> str:
        digest = hashlib.sha256()
        connection = self.storage._connection()
        tables = connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        for table in tables:
            name = str(table["name"])
            if name in {"maintenance_jobs", "plans"}:
                continue
            digest.update(name.encode("utf-8"))
            digest.update((table["sql"] or "").encode("utf-8"))
            try:
                rows = connection.execute(
                    f'SELECT * FROM "{name}" ORDER BY rowid'
                ).fetchall()
            except sqlite3.OperationalError:
                rows = connection.execute(f'SELECT * FROM "{name}"').fetchall()
            for row in rows:
                values = [
                    value.hex() if isinstance(value, bytes) else value
                    for value in tuple(row)
                ]
                digest.update(
                    json.dumps(
                        values,
                        ensure_ascii=False,
                        sort_keys=True,
                        default=str,
                        separators=(",", ":"),
                    ).encode("utf-8")
                )
                digest.update(b"\n")
        if self.media_root.is_dir():
            for path in sorted(self.media_root.rglob("*")):
                if path.is_symlink():
                    raise StorageError("图片目录含有符号链接，无法恢复。")
                if path.is_file():
                    digest.update(
                        path.relative_to(self.media_root).as_posix().encode("utf-8")
                    )
                    digest.update(backup_archive.hash_file(path).encode("ascii"))
        return digest.hexdigest()

    def _build_backup(self, now: int) -> Path:
        """只在复制数据库时占用数据库锁；图片按内容命名、不会改写，读取和打包时不锁，
        以免图片较多时群消息长时间等待。"""

        path = self._temporary_artifact("full-backup-")
        with tempfile.TemporaryDirectory(prefix="daily-bonds-backup-") as temp:
            root = Path(temp)
            database = root / "database.sqlite3"
            with self.storage._lock:
                target = sqlite3.connect(database)
                try:
                    self.storage._connection().backup(target)
                finally:
                    target.close()
                _config, configuration_revision = self.storage.get_settings()
            target = sqlite3.connect(database)
            target.row_factory = sqlite3.Row
            try:
                result = target.execute("PRAGMA integrity_check").fetchall()
                if len(result) != 1 or result[0][0] != "ok":
                    raise StorageError("数据库未通过完整性检查，未生成备份。")
                schema_rows = target.execute(
                    "SELECT version,checksum FROM schema_migrations ORDER BY version"
                ).fetchall()
                media_rows = target.execute(
                    "SELECT hash,relative_path,byte_size FROM media_blobs ORDER BY hash"
                ).fetchall()
                configuration_rows = target.execute(
                    "SELECT scope_key,revision,schema_version FROM settings ORDER BY scope_key"
                ).fetchall()
            finally:
                target.close()
            members = [("database.sqlite3", database)]
            files: dict[str, dict[str, Any]] = {}
            for row in media_rows:
                raw_relative = str(row["relative_path"])
                relative = PurePosixPath(raw_relative)
                if (
                    "\\" in raw_relative
                    or ":" in raw_relative
                    or relative.as_posix() != raw_relative
                    or relative.is_absolute()
                    or not relative.parts
                    or any(part in {"", ".", ".."} for part in relative.parts)
                ):
                    raise StorageError("数据库里的图片路径无效，未生成备份。")
                media_file = self.media_root.joinpath(*relative.parts)
                if any(
                    parent.is_symlink()
                    for parent in (media_file, *media_file.parents)
                    if parent == self.media_root or self.media_root in parent.parents
                ):
                    raise StorageError("图片目录含有符号链接，无法备份。")
                if (
                    not media_file.is_file()
                    or media_file.stat().st_size != int(row["byte_size"])
                    or backup_archive.hash_file(media_file) != row["hash"]
                ):
                    raise StorageError(
                        f"图片 {row['hash'][:12]} 丢失或损坏，请重新上传后再备份。"
                    )
                name = media_file.relative_to(self.data_root).as_posix()
                members.append((name, media_file))
                files[name] = {"bytes": int(row["byte_size"]), "sha256": row["hash"]}
            database_schema = {
                "version": max((int(row[0]) for row in schema_rows), default=0),
                "migrations": [
                    {"version": int(row[0]), "sha256": str(row[1])}
                    for row in schema_rows
                ],
            }
            manifest = {
                "format": backup_archive.BACKUP_FORMAT,
                "schema_version": 1,
                "created_at": now,
                "database_schema": database_schema,
                "configuration_versions": [
                    {
                        "scope_key": str(row["scope_key"]),
                        "revision": int(row["revision"]),
                        "schema_version": int(row["schema_version"]),
                    }
                    for row in configuration_rows
                ],
                "configuration_revision": configuration_revision,
                "files": files,
            }
            files["database.sqlite3"] = {
                "bytes": database.stat().st_size,
                "sha256": backup_archive.hash_file(database),
            }
            with zipfile.ZipFile(
                path, "w", compression=zipfile.ZIP_DEFLATED
            ) as archive:
                archive.writestr(
                    "backup.json", json.dumps(manifest, separators=(",", ":"))
                )
                for name, member in members:
                    # 图片本身已压缩，再压只费时间。
                    stored = member is not database
                    archive.write(member, name, zipfile.ZIP_STORED if stored else None)
        return path

    def _inspect_database(self, path: Path, manifest: dict[str, Any]) -> dict[str, Any]:
        connection = open_copy(path)
        try:
            integrity = connection.execute("PRAGMA integrity_check").fetchall()
            foreign = connection.execute("PRAGMA foreign_key_check").fetchall()
            if len(integrity) != 1 or integrity[0][0] != "ok" or foreign:
                raise ValueError("备份中的数据库未通过完整性检查。")
            tables = {
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            required = {
                "schema_migrations",
                "settings",
                "characters",
                "pools",
                "relationships",
                "media_blobs",
                "scopes",
                "maintenance_jobs",
                "web_admin_audit",
            }
            if not required.issubset(tables):
                raise ValueError("备份中的数据库缺少本插件的数据表。")
            migrations = connection.execute(
                "SELECT version,checksum FROM schema_migrations ORDER BY version"
            ).fetchall()
            applied = [
                {"version": int(row[0]), "sha256": str(row[1])} for row in migrations
            ]
            database_schema = {
                "version": max((item["version"] for item in applied), default=0),
                "migrations": applied,
            }
            if not self.storage.accepts_migration_chain(
                applied
            ) or database_schema != manifest.get("database_schema"):
                raise ValueError(
                    "备份与当前插件的数据库版本不一致；请在较新的版本里恢复，或解压后用“导入旧数据库”导入其中的 database.sqlite3。"
                )
            configuration_versions = [
                {
                    "scope_key": str(row[0]),
                    "revision": int(row[1]),
                    "schema_version": int(row[2]),
                }
                for row in connection.execute(
                    "SELECT scope_key,revision,schema_version FROM settings ORDER BY scope_key"
                )
            ]
            if configuration_versions != manifest.get("configuration_versions"):
                raise ValueError("备份的配置版本信息与数据库不符。")
            media_rows = connection.execute(
                "SELECT hash,relative_path,byte_size FROM media_blobs ORDER BY hash"
            ).fetchall()
            for row in media_rows:
                raw_relative = str(row["relative_path"])
                relative = PurePosixPath(raw_relative)
                if (
                    "\\" in raw_relative
                    or ":" in raw_relative
                    or relative.as_posix() != raw_relative
                    or relative.is_absolute()
                    or not relative.parts
                    or any(part in {"", ".", ".."} for part in relative.parts)
                ):
                    raise ValueError("备份数据库里的图片路径无效。")
                media_file = path.parent.joinpath("media", *relative.parts)
                if (
                    not media_file.is_file()
                    or media_file.stat().st_size != int(row["byte_size"])
                    or backup_archive.hash_file(media_file) != row["hash"]
                ):
                    raise ValueError(f"备份缺少图片 {row['hash'][:12]}，或图片已损坏。")
            counts = {
                name: int(
                    connection.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                )
                for name in sorted(required)
            }
            scopes = [
                dict(row)
                for row in connection.execute(
                    "SELECT id,platform_id,self_id,group_id,umo FROM scopes ORDER BY id"
                ).fetchall()
            ]
            pending_invites = int(
                connection.execute(
                    "SELECT COUNT(*) FROM gift_invites WHERE state='pending'"
                ).fetchone()[0]
            )
            return {
                "integrity": "ok",
                "foreign_key_errors": 0,
                "tables": counts,
                "database_bytes": path.stat().st_size,
                "scopes": scopes,
                "pending_invites_to_invalidate": pending_invites,
                "configuration_versions": configuration_versions,
            }
        finally:
            connection.close()

    def _finalize_restored_state(self, now: int) -> None:
        db = self.storage._connection()
        scope_ids = [
            int(row[0])
            for row in db.execute("SELECT id FROM scopes ORDER BY id").fetchall()
        ]
        for scope_id in scope_ids:
            config, _revision = self.storage.get_settings(scope_id)
            reset = config["reset"]
            self.storage.ensure_current_period(
                scope_id, now, str(reset["timezone"]), str(reset["time"])
            )

    def _create_job(
        self, kind: str, artifact: Path, actor: str, now: int, report: dict[str, Any]
    ) -> dict[str, Any]:
        job_id = str(uuid.uuid4())
        target_dir = self.jobs_root / job_id
        target_dir.mkdir(parents=True, exist_ok=False)
        target = target_dir / "artifact.zip"
        artifact.replace(target)
        digest = backup_archive.hash_file(target)
        response = {
            "job_id": job_id,
            "kind": kind,
            "state": "completed",
            "bytes": target.stat().st_size,
            "sha256": digest,
            "expires_at": now + 86400,
            "download": f"backups/downloads/{job_id}",
        }
        _config, revision = self.storage.get_settings()
        with self.storage.transaction() as db:
            db.execute(
                "INSERT INTO maintenance_jobs(id,kind,actor,state,expected_revision,staged_manifest_hash,report_json,created_at,expires_at) VALUES(?,?,?,'completed',?,?,?,?,?)",
                (
                    job_id,
                    kind,
                    actor,
                    str(revision),
                    digest,
                    json.dumps({**report, **response}, ensure_ascii=False),
                    now,
                    now + 86400,
                ),
            )
        return response

    def _temporary_artifact(self, prefix: str) -> Path:
        self.jobs_root.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix=prefix, suffix=".zip", dir=self.jobs_root
        )
        os.close(descriptor)
        return Path(name)


def _scope_identity(scope: Mapping[str, Any]) -> tuple[str, ...]:
    return tuple(str(scope.get(key, "")) for key in _SCOPE_KEYS)
