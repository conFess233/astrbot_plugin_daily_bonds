"""Revision checked catalog editing and content-addressed media management."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...models.errors import StorageError
from ..config_schema import shared_defaults
from ..plans import (
    AuditEntry,
    PlanContext,
    PlanDraft,
    PlanKind,
    PlanOutcome,
    change,
    rehearse,
    summarize,
)
from ..storage import SQLiteStorage
from .ingest import (
    CharacterEntry,
    MediaItem,
    inspect_uploaded_image,
    store_media,
    write_character,
    write_pool,
)

_ID = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,127}$")
_HASH = re.compile(r"^[0-9a-f]{64}$")
_GENDERS = {"female", "male", "unspecified"}
_MODES = {"wife", "husband"}
_GENDER_LABELS = {"female": "女", "male": "男", "unspecified": "未指定"}
_MODE_LABELS = {"wife": "老婆池", "husband": "老公池"}
_BATCH_LABELS = {
    "enable": "批量启用角色",
    "disable": "批量停用角色",
    "add_pool": "批量加入角色池",
    "remove_pool": "批量移出角色池",
}
_MAX_NAME = 120
_MAX_IMAGE_BYTES = 12 * 1024 * 1024
_MAX_PIXELS = 40_000_000


class CatalogAdminService:
    def __init__(self, storage: SQLiteStorage, media_root: Path) -> None:
        self.storage = storage
        self.media_root = media_root

    def plan_kinds(self) -> list[PlanKind]:
        return [
            PlanKind(
                "character.save",
                self.prepare_character,
                apply=lambda db, _context, data, _: self.save_character(db, data),
            ),
            PlanKind(
                "character.batch",
                self.prepare_batch,
                apply=lambda db, _context, data, _: self._batch_characters(db, data),
            ),
            PlanKind("character.delete", self.prepare_delete, apply=self._delete),
            PlanKind(
                "pool.save",
                self.prepare_pool,
                apply=lambda db, _context, data, _: self._save_pool(db, data),
            ),
            PlanKind("pool.delete", self.prepare_delete, apply=self._delete),
        ]

    def list_characters(
        self,
        *,
        query: str = "",
        limit: int = 50,
        offset: int = 0,
        pool_id: str = "",
        gender: str = "",
        status: str = "",
    ) -> dict[str, Any]:
        """分页列出角色，附封面图与所属角色池。

        `pool_id` 为空表示全部，`-` 表示未加入任何角色池；`status` 可为
        `missing_images`（没有图片）、`disabled`（停用）或 `enabled`（启用）。`stats` 统计的是
        去掉 `status` 条件后的结果，供筛选栏显示数量。
        """

        limit = max(1, min(int(limit), 100))
        offset = max(0, min(int(offset), 1_000_000))
        term = query.strip()[:100]
        if gender not in {"", "female", "male", "unspecified"}:
            raise ValueError("性别筛选无效。")
        if status not in {"", "missing_images", "disabled", "enabled"}:
            raise ValueError("状态筛选无效。")
        where = "c.deleted_at IS NULL"
        args: list[Any] = []
        if term:
            where += " AND (c.id LIKE ? OR c.name LIKE ? OR c.aliases_json LIKE ?)"
            args.extend([f"%{term}%"] * 3)
        if pool_id == "-":
            where += """ AND NOT EXISTS (SELECT 1 FROM pool_members pm JOIN pools p
                        ON p.id=pm.pool_id AND p.deleted_at IS NULL WHERE pm.character_id=c.id)"""
        elif pool_id:
            where += " AND EXISTS (SELECT 1 FROM pool_members pm WHERE pm.character_id=c.id AND pm.pool_id=?)"
            args.append(pool_id[:128])
        if gender:
            where += " AND c.gender=?"
            args.append(gender)
        no_images = (
            "NOT EXISTS (SELECT 1 FROM character_images ci WHERE ci.character_id=c.id)"
        )
        filtered = (
            where
            + {
                "": "",
                "missing_images": f" AND {no_images}",
                "disabled": " AND c.enabled=0",
                "enabled": " AND c.enabled=1",
            }[status]
        )
        with self.storage.read() as db:
            stats = db.execute(
                f"""SELECT COUNT(*) AS total,
                           COALESCE(SUM({no_images}),0) AS missing_images,
                           COALESCE(SUM(c.enabled=0),0) AS disabled
                    FROM characters c WHERE {where}""",
                args,
            ).fetchone()
            total = int(
                db.execute(
                    f"SELECT COUNT(*) FROM characters c WHERE {filtered}", args
                ).fetchone()[0]
            )
            rows = db.execute(
                f"""SELECT c.id,c.name,c.aliases_json,c.gender,c.enabled,c.revision,c.provenance_json,
                           (SELECT COUNT(*) FROM character_images ci WHERE ci.character_id=c.id) AS image_count,
                           (SELECT ci.media_hash FROM character_images ci WHERE ci.character_id=c.id
                            ORDER BY ci.ordinal LIMIT 1) AS cover_hash,
                           (SELECT GROUP_CONCAT(pm.pool_id, char(31)) FROM pool_members pm
                            JOIN pools p ON p.id=pm.pool_id AND p.deleted_at IS NULL
                            WHERE pm.character_id=c.id) AS pool_ids
                    FROM characters c WHERE {filtered} ORDER BY c.name,c.id LIMIT ? OFFSET ?""",
                (*args, limit, offset),
            ).fetchall()
        items = []
        for row in rows:
            item = self._character_dict(row)
            item["cover_hash"] = row["cover_hash"] or ""
            item["pool_ids"] = row["pool_ids"].split("\x1f") if row["pool_ids"] else []
            items.append(item)
        return {
            "items": items,
            "total": total,
            "limit": limit,
            "offset": offset,
            "stats": {
                key: int(stats[key]) for key in ("total", "missing_images", "disabled")
            },
        }

    def get_character(self, character_id: str) -> dict[str, Any] | None:
        with self.storage.read() as db:
            row = db.execute(
                "SELECT * FROM characters WHERE id=? AND deleted_at IS NULL",
                (character_id,),
            ).fetchone()
            if row is None:
                return None
            images = db.execute(
                "SELECT ci.media_hash,ci.ordinal,mb.mime_type,mb.width,mb.height,mb.byte_size FROM character_images ci JOIN media_blobs mb ON mb.hash=ci.media_hash WHERE ci.character_id=? ORDER BY ci.ordinal,ci.media_hash",
                (character_id,),
            ).fetchall()
            pools = db.execute(
                "SELECT p.id,p.name,p.mode FROM pools p JOIN pool_members pm ON pm.pool_id=p.id WHERE pm.character_id=? AND p.deleted_at IS NULL ORDER BY p.mode,p.name",
                (character_id,),
            ).fetchall()
            snapshots = int(
                db.execute(
                    "SELECT COUNT(*) FROM relationships r WHERE r.subject_kind='character' AND r.subject_id=?",
                    (character_id,),
                ).fetchone()[0]
            )
        result = self._character_dict(row)
        result.update(
            {
                "images": [dict(item) for item in images],
                "pools": [dict(item) for item in pools],
                "snapshot_references": snapshots,
            }
        )
        return result

    def list_pools(self) -> list[dict[str, Any]]:
        with self.storage.read() as db:
            rows = db.execute(
                """SELECT p.id,p.name,p.mode,p.builtin,p.revision,COUNT(c.id) AS character_count,
                          COALESCE(GROUP_CONCAT(c.id, char(31)), '') AS character_ids
                   FROM pools p LEFT JOIN pool_members pm ON pm.pool_id=p.id
                   LEFT JOIN characters c ON c.id=pm.character_id AND c.deleted_at IS NULL
                   WHERE p.deleted_at IS NULL GROUP BY p.id ORDER BY p.mode,p.name"""
            ).fetchall()
        return [dict(row) for row in rows]

    def prepare_character(
        self, _context: PlanContext, payload: Mapping[str, Any]
    ) -> PlanDraft:
        character_id = self._identifier(payload.get("id"), "角色 ID")
        name = self._text(payload.get("name"), "角色名称", _MAX_NAME)
        gender = payload.get("gender")
        enabled = payload.get("enabled")
        aliases = payload.get("aliases", [])
        pool_ids = payload.get("pool_ids", [])
        image_hashes = payload.get("image_hashes", [])
        provenance = payload.get("provenance", {})
        expected = payload.get("expected_revision")
        if gender not in _GENDERS or not isinstance(enabled, bool):
            raise ValueError("角色性别或启用状态无效。")
        aliases = self._string_list(aliases, "别名", maximum=30, item_max=80)
        pool_ids = self._string_list(
            pool_ids, "角色池", maximum=100, item_max=64, unique=True
        )
        image_hashes = self._string_list(
            image_hashes, "图片", maximum=None, item_max=64, unique=True
        )
        if any(not _HASH.fullmatch(value) for value in image_hashes):
            raise ValueError("图片 SHA-256 格式无效。")
        if (
            not isinstance(provenance, dict)
            or len(json.dumps(provenance, ensure_ascii=False)) > 20_000
        ):
            raise ValueError("来源信息格式无效或超过大小限制。")
        if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
            raise ValueError("expected_revision 必须是非负整数。")
        normalized = {
            "id": character_id,
            "name": name,
            "gender": gender,
            "enabled": enabled,
            "aliases": aliases,
            "pool_ids": pool_ids,
            "image_hashes": image_hashes,
            "provenance": provenance,
            "expected_revision": expected,
        }
        rehearse(self.storage, lambda db: self.save_character(db, normalized))
        before = self.get_character(character_id)
        return PlanDraft(
            summary=summarize(
                "保存角色" if before else "新建角色",
                subjects=[{"role": "角色", "id": character_id, "name": name}],
                changes=_character_changes(before, normalized),
            ),
            data=normalized,
        )

    def save_character(self, db: Any, data: dict[str, Any]) -> PlanOutcome:
        """按修订号整体保存角色；角色编辑与批量传图共用。"""

        written = write_character(
            db,
            CharacterEntry(
                id=data["id"],
                name=data["name"],
                gender=data["gender"],
                enabled=data["enabled"],
                aliases=data["aliases"],
                provenance=data["provenance"],
                image_hashes=data["image_hashes"],
                pool_ids=data["pool_ids"],
            ),
            expected_revision=data["expected_revision"],
        )
        revision = written.revision
        return PlanOutcome(
            {"id": data["id"], "revision": revision},
            AuditEntry(
                "character.save", "character", data["id"], {"revision": revision}
            ),
        )

    def prepare_batch(
        self, _context: PlanContext, payload: Mapping[str, Any]
    ) -> PlanDraft:
        """批量启用、停用角色，或把角色加入、移出一个角色池。"""

        ids = self._string_list(
            payload.get("ids", []), "角色", maximum=500, item_max=64, unique=True
        )
        action = payload.get("action")
        if not ids:
            raise ValueError("请至少选择一个角色。")
        if action not in {"enable", "disable", "add_pool", "remove_pool"}:
            raise ValueError("批量操作类型无效。")
        data: dict[str, Any] = {"ids": ids, "action": action}
        if action in {"add_pool", "remove_pool"}:
            data["pool_id"] = self._identifier(payload.get("pool_id"), "角色池 ID")
        result = rehearse(
            self.storage, lambda db: self._batch_characters(db, data)
        ).result
        subjects = []
        if "pool_id" in data:
            pool = next(p for p in self.list_pools() if p["id"] == data["pool_id"])
            subjects.append({"role": "角色池", "id": pool["id"], "name": pool["name"]})
        notes = []
        if result["unchanged"]:
            notes.append(f"{result['unchanged']} 个角色无需改动。")
        if result["mismatched"]:
            notes.append(
                f"{len(result['mismatched'])} 个角色性别与角色池不符，不加入。"
            )
        return PlanDraft(
            summary=summarize(
                _BATCH_LABELS[action],
                subjects=subjects,
                changes=[change("将改动的角色数", 0, result["updated"])],
                notes=notes,
            ),
            data=data,
            details=result,
        )

    def _batch_characters(self, db: Any, data: dict[str, Any]) -> PlanOutcome:
        marks = ",".join("?" for _ in data["ids"])
        rows = db.execute(
            f"SELECT id,gender,enabled FROM characters WHERE deleted_at IS NULL AND id IN ({marks})",
            data["ids"],
        ).fetchall()
        if len(rows) != len(data["ids"]):
            raise ValueError("所选角色不存在或已被删除，请刷新列表。")
        action = data["action"]
        updated = 0
        mismatched: list[str] = []
        if action in {"enable", "disable"}:
            enabled = int(action == "enable")
            changed = [row["id"] for row in rows if int(row["enabled"]) != enabled]
            for character_id in changed:
                db.execute(
                    "UPDATE characters SET enabled=?,revision=revision+1 WHERE id=?",
                    (enabled, character_id),
                )
            updated = len(changed)
        else:
            pool = db.execute(
                "SELECT mode FROM pools WHERE id=? AND deleted_at IS NULL",
                (data["pool_id"],),
            ).fetchone()
            if pool is None:
                raise ValueError("角色池不存在或已删除。")
            expected = "female" if pool["mode"] == "wife" else "male"
            for row in rows:
                if action == "add_pool":
                    if row["gender"] not in (expected, "unspecified"):
                        mismatched.append(str(row["id"]))
                        continue
                    updated += db.execute(
                        "INSERT OR IGNORE INTO pool_members(pool_id,character_id) VALUES(?,?)",
                        (data["pool_id"], row["id"]),
                    ).rowcount
                else:
                    updated += db.execute(
                        "DELETE FROM pool_members WHERE pool_id=? AND character_id=?",
                        (data["pool_id"], row["id"]),
                    ).rowcount
            if updated:
                db.execute(
                    "UPDATE pools SET revision=revision+1 WHERE id=?",
                    (data["pool_id"],),
                )
        return PlanOutcome(
            {
                "updated": updated,
                "unchanged": len(rows) - updated - len(mismatched),
                "mismatched": mismatched,
            },
            AuditEntry(
                f"character.batch.{action}",
                "character",
                data.get("pool_id", "*"),
                {"count": len(data["ids"]), "updated": updated},
            ),
        )

    def prepare_pool(
        self, _context: PlanContext, payload: Mapping[str, Any]
    ) -> PlanDraft:
        data = {
            "id": self._identifier(payload.get("id"), "角色池 ID"),
            "name": self._text(payload.get("name"), "角色池名称", _MAX_NAME),
            "mode": payload.get("mode"),
            "character_ids": self._string_list(
                payload.get("character_ids", []),
                "角色",
                maximum=5000,
                item_max=64,
                unique=True,
            ),
            "expected_revision": payload.get("expected_revision"),
        }
        if (
            data["mode"] not in _MODES
            or isinstance(data["expected_revision"], bool)
            or not isinstance(data["expected_revision"], int)
            or data["expected_revision"] < 0
        ):
            raise ValueError("角色池类型或版本无效。")
        rehearse(self.storage, lambda db: self._save_pool(db, data))
        before = next((p for p in self.list_pools() if p["id"] == data["id"]), None)
        old = (
            set(filter(None, before["character_ids"].split("\x1f")))
            if before
            else set()
        )
        new = set(data["character_ids"])
        changes = [
            change(label, previous, current)
            for label, previous, current in (
                ("名称", before["name"] if before else None, data["name"]),
                (
                    "类型",
                    _MODE_LABELS[before["mode"]] if before else None,
                    _MODE_LABELS[data["mode"]],
                ),
                ("角色数", len(old), len(new)),
            )
            if previous != current
        ]
        return PlanDraft(
            summary=summarize(
                "保存角色池" if before else "新建角色池",
                subjects=[{"role": "角色池", "id": data["id"], "name": data["name"]}],
                changes=changes,
            ),
            data=data,
            details={"added": sorted(new - old), "removed": sorted(old - new)},
        )

    def _save_pool(self, db: Any, data: dict[str, Any]) -> PlanOutcome:
        revision = write_pool(
            db,
            data["id"],
            data["name"],
            data["mode"],
            data["character_ids"],
            expected_revision=data["expected_revision"],
        )
        return PlanOutcome(
            {"id": data["id"], "revision": revision},
            AuditEntry("pool.save", "pool", data["id"], {"revision": revision}),
        )

    def prepare_delete(
        self, context: PlanContext, payload: Mapping[str, Any]
    ) -> PlanDraft:
        kind = context.kind.removesuffix(".delete")
        entity_id = self._identifier(payload.get("id"), "目标 ID")
        reason = self._text(payload.get("reason") or "管理页删除", "删除原因", 500)
        table = "characters" if kind == "character" else "pools"
        with self.storage.read() as db:
            row = db.execute(
                f"SELECT name,revision,deleted_at FROM {table} WHERE id=?",
                (entity_id,),
            ).fetchone()
            if row is None or row["deleted_at"] is not None:
                raise ValueError("目标不存在或已删除。")
            if kind == "character":
                impact = {
                    "pool_memberships": int(
                        db.execute(
                            "SELECT COUNT(*) FROM pool_members WHERE character_id=?",
                            (entity_id,),
                        ).fetchone()[0]
                    ),
                    "relationships": int(
                        db.execute(
                            "SELECT COUNT(*) FROM relationships WHERE subject_kind='character' AND subject_id=?",
                            (entity_id,),
                        ).fetchone()[0]
                    ),
                    "snapshots_retained": True,
                }
            else:
                settings_references = []
                settings_revision_snapshot = []
                for setting in db.execute(
                    "SELECT scope_key,value_json,revision FROM settings"
                ).fetchall():
                    value = json.loads(setting["value_json"])
                    settings_revision_snapshot.append(
                        {
                            "scope_key": setting["scope_key"],
                            "revision": int(setting["revision"]),
                        }
                    )
                    referenced_modes = [
                        mode
                        for mode in sorted(_MODES)
                        if entity_id in _stored_pools(value, setting["scope_key"], mode)
                    ]
                    if referenced_modes:
                        settings_references.append(
                            {
                                "scope_key": setting["scope_key"],
                                "revision": int(setting["revision"]),
                                "modes": referenced_modes,
                            }
                        )
                impact = {
                    "pool_memberships": int(
                        db.execute(
                            "SELECT COUNT(*) FROM pool_members WHERE pool_id=?",
                            (entity_id,),
                        ).fetchone()[0]
                    ),
                    "settings_references": settings_references,
                    "settings_revision_snapshot": settings_revision_snapshot,
                    "active_relationships_unchanged": True,
                }
        if kind == "character":
            counted = (
                (impact["pool_memberships"], "从 {} 个角色池移除。"),
                (impact["relationships"], "已有的 {} 段关系保留原有名称与图片。"),
            )
        else:
            counted = (
                (impact["pool_memberships"], "池内 {} 个角色保留，只解除归属。"),
                (
                    len(impact["settings_references"]),
                    "{} 处配置正在使用此角色池，会一并移除。",
                ),
            )
        notes = [template.format(count) for count, template in counted if count]
        return PlanDraft(
            summary=summarize(
                "删除角色" if kind == "character" else "删除角色池",
                subjects=[
                    {
                        "role": "角色" if kind == "character" else "角色池",
                        "id": entity_id,
                        "name": row["name"],
                    }
                ],
                changes=[change("状态", "使用中", "已删除")],
                notes=[*notes, "删除后编号不能再次使用。"],
            ),
            data={
                "entity_kind": kind,
                "entity_id": entity_id,
                "revision": int(row["revision"]),
                "impact": impact,
                "reason": reason,
            },
            details={"impact": impact},
        )

    def _delete(
        self,
        db: Any,
        context: PlanContext,
        data: dict[str, Any],
        _choices: Mapping[str, Any],
    ) -> PlanOutcome:
        table = "characters" if data["entity_kind"] == "character" else "pools"
        row = db.execute(
            f"SELECT revision,deleted_at FROM {table} WHERE id=?", (data["entity_id"],)
        ).fetchone()
        if (
            row is None
            or row["deleted_at"] is not None
            or int(row["revision"]) != data["revision"]
        ):
            raise StorageError("删除目标已变化，请重新生成计划。")
        if data["entity_kind"] == "pool":
            snapshot = data["impact"]["settings_revision_snapshot"]
            if len(snapshot) != int(
                db.execute("SELECT COUNT(*) FROM settings").fetchone()[0]
            ):
                raise StorageError("角色池配置作用域已变化，请重新生成计划。")
            for reference in snapshot:
                current = db.execute(
                    "SELECT revision FROM settings WHERE scope_key=?",
                    (reference["scope_key"],),
                ).fetchone()
                if current is None or int(current["revision"]) != int(
                    reference["revision"]
                ):
                    raise StorageError("角色池配置引用已变化，请重新生成计划。")
        if data["entity_kind"] == "character":
            db.execute(
                "UPDATE characters SET enabled=0,deleted_at=?,revision=revision+1 WHERE id=?",
                (context.now, data["entity_id"]),
            )
            db.execute(
                "DELETE FROM pool_members WHERE character_id=?", (data["entity_id"],)
            )
        else:
            db.execute(
                "UPDATE pools SET deleted_at=?,revision=revision+1 WHERE id=?",
                (context.now, data["entity_id"]),
            )
            db.execute("DELETE FROM pool_members WHERE pool_id=?", (data["entity_id"],))
            self._remove_pool_from_settings(
                db, data["entity_id"], context.now, context.actor
            )
        return PlanOutcome(
            {"deleted": True, "entity_id": data["entity_id"]},
            AuditEntry(
                f"{data['entity_kind']}.delete",
                data["entity_kind"],
                data["entity_id"],
                data["impact"],
                data["reason"],
            ),
        )

    @staticmethod
    def _remove_pool_from_settings(db: Any, pool_id: str, now: int, actor: str) -> None:
        for row in db.execute(
            "SELECT scope_key,value_json,revision FROM settings"
        ).fetchall():
            value = json.loads(row["value_json"])
            changed = False
            for mode in sorted(_MODES):
                pools = _stored_pools(value, row["scope_key"], mode)
                if pool_id in pools:
                    value.setdefault("modes", {}).setdefault(mode, {})["pool_ids"] = [
                        item for item in pools if item != pool_id
                    ]
                    changed = True
            if changed:
                db.execute(
                    "UPDATE settings SET value_json=?,revision=revision+1,updated_at=?,updated_by=? WHERE scope_key=?",
                    (
                        json.dumps(value, ensure_ascii=False),
                        now,
                        actor,
                        row["scope_key"],
                    ),
                )

    def upload_media(self, payload: bytes, *, now: int) -> dict[str, Any]:
        if not payload or len(payload) > _MAX_IMAGE_BYTES:
            raise ValueError("图片文件为空或超过 12 MiB 限制。")
        width, height, extension, mime_type = inspect_uploaded_image(
            payload, _MAX_PIXELS
        )
        digest = hashlib.sha256(payload).hexdigest()
        item = MediaItem(
            digest=digest,
            extension=extension,
            mime_type=mime_type,
            byte_size=len(payload),
            width=width,
            height=height,
            load=lambda: payload,
        )
        with self.storage.transaction() as db:
            store_media(db, self.media_root, item, now)
        return {
            "hash": digest,
            "mime_type": mime_type,
            "byte_size": len(payload),
            "width": width,
            "height": height,
        }

    def get_media(self, digest: str) -> tuple[Path, str] | None:
        if not _HASH.fullmatch(digest):
            return None
        with self.storage.read() as db:
            row = db.execute(
                "SELECT relative_path,mime_type FROM media_blobs WHERE hash=?",
                (digest,),
            ).fetchone()
        if row is None:
            return None
        target = (self.media_root / row["relative_path"]).resolve()
        root = self.media_root.resolve()
        if root not in target.parents or not target.is_file():
            return None
        return target, str(row["mime_type"])

    def catalog_summary(self) -> dict[str, int]:
        with self.storage.read() as db:
            characters = int(
                db.execute(
                    "SELECT COUNT(*) FROM characters WHERE deleted_at IS NULL"
                ).fetchone()[0]
            )
            enabled = int(
                db.execute(
                    "SELECT COUNT(*) FROM characters WHERE deleted_at IS NULL AND enabled=1"
                ).fetchone()[0]
            )
            pools = int(
                db.execute(
                    "SELECT COUNT(*) FROM pools WHERE deleted_at IS NULL"
                ).fetchone()[0]
            )
            complete = int(
                db.execute(
                    "SELECT COUNT(DISTINCT c.id) FROM characters c JOIN character_images ci ON ci.character_id=c.id WHERE c.deleted_at IS NULL AND c.enabled=1"
                ).fetchone()[0]
            )
        return {
            "characters": characters,
            "enabled_characters": enabled,
            "pools": pools,
            "enabled_with_images": complete,
        }

    @staticmethod
    def _character_dict(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"],
            "name": row["name"],
            "aliases": json.loads(row["aliases_json"]),
            "gender": row["gender"],
            "enabled": bool(row["enabled"]),
            "revision": int(row["revision"]),
            "provenance": json.loads(row["provenance_json"]),
            "image_count": int(row["image_count"])
            # sqlite3.Row 的 in 比较的是值而非列名，必须保留 keys()。
            if "image_count" in row.keys()  # noqa: SIM118
            else 0,
        }

    @staticmethod
    def _identifier(value: Any, label: str) -> str:
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise ValueError(
                f"{label} 格式无效，只能使用小写字母、数字、点、下划线和连字符。"
            )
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

    @classmethod
    def _string_list(
        cls,
        value: Any,
        label: str,
        *,
        maximum: int | None,
        item_max: int,
        unique: bool = False,
    ) -> list[str]:
        if not isinstance(value, list) or (
            maximum is not None and len(value) > maximum
        ):
            raise ValueError(f"{label}列表无效或项目过多。")
        result = [cls._text(item, label, item_max) for item in value]
        if unique and len(result) != len(set(result)):
            raise ValueError(f"{label}不能重复。")
        return result


def _character_changes(
    before: Mapping[str, Any] | None, after: Mapping[str, Any]
) -> list[dict[str, Any]]:
    old = before or {}
    old_images = [image["media_hash"] for image in old.get("images", [])]
    pairs = (
        ("名称", old.get("name"), after["name"]),
        ("别名", old.get("aliases", []), after["aliases"]),
        (
            "性别",
            _GENDER_LABELS.get(old.get("gender", "")),
            _GENDER_LABELS[after["gender"]],
        ),
        ("启用", old.get("enabled"), after["enabled"]),
        (
            "角色池",
            sorted(pool["id"] for pool in old.get("pools", [])),
            sorted(after["pool_ids"]),
        ),
    )
    changes = [change(*pair) for pair in pairs if pair[1] != pair[2]]
    if old_images != after["image_hashes"]:
        changes.append(
            {
                **change("图片", len(old_images), len(after["image_hashes"])),
                "added": len(set(after["image_hashes"]) - set(old_images)),
                "removed": len(set(old_images) - set(after["image_hashes"])),
            }
        )
    return changes


def _stored_pools(value: Mapping[str, Any], scope_key: str, mode: str) -> list[str]:
    """设置里实际生效的卡池：全局配置只存改动，没写的沿用默认；群覆盖没写表示继承。"""

    pools = value.get("modes", {}).get(mode, {}).get("pool_ids")
    if pools is None and scope_key == "global":
        pools = shared_defaults()["modes"][mode]["pool_ids"]
    return list(pools) if isinstance(pools, list) else []
