"""Preview and commit JSON/ZIP catalog packs without extracting untrusted paths."""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ...models.errors import InvalidInputError, StorageError
from ..plans import (
    AuditEntry,
    PlanContext,
    PlanDraft,
    PlanKind,
    PlanOutcome,
    change,
    summarize,
)
from ..storage import SQLiteStorage
from . import package
from .ingest import (
    CharacterEntry,
    MediaItem,
    inspect_image,
    seed_pool,
    store_media,
    write_character,
    write_content,
)
from .safe_fetch import (
    _mime_matches,
    _read_archive_image,
    _SafeImageFetcher,
)

_PLAN_TTL_SECONDS = 86400
_HASH = re.compile(r"^[0-9a-f]{64}$")


class CatalogImportService:
    def __init__(self, storage: SQLiteStorage, data_root: Path) -> None:
        self.storage = storage
        self.media_root = data_root / "media"

    def plan_kinds(self) -> list[PlanKind]:
        return [PlanKind("catalog.import", self.prepare, run=self.commit)]

    async def prepare(
        self, context: PlanContext, _params: Mapping[str, Any]
    ) -> PlanDraft:
        if context.upload is None:
            raise ValueError("请选择 JSON 或 ZIP 角色包。")
        config, _revision = await asyncio.to_thread(self.storage.get_settings)
        plan = await self._read_source(
            context.upload,
            context.stage,
            limits=config["resources"],
            timeout=float(config["resources"]["http_timeout_seconds"]),
        )
        counts = self._summary(plan)
        return PlanDraft(
            summary=summarize(
                "导入角色包",
                subjects=[
                    {
                        "role": "角色包",
                        "id": plan["pack_id"],
                        "name": plan["pack_version"],
                    }
                ],
                changes=[
                    change("新增或更新的角色", 0, counts["characters_valid"]),
                    change("图片", 0, counts["images_staged"]),
                ],
                notes=[
                    f"{counts['characters_conflict']} 个角色已存在，需选择跳过或更新。",
                    f"{counts['characters_invalid']} 个角色无效，不会导入。",
                ],
            ),
            data=plan,
            details={
                "pack_id": plan["pack_id"],
                "pack_version": plan["pack_version"],
                **counts,
                "items": self._public_items(plan),
            },
            ttl=_PLAN_TTL_SECONDS,
        )

    async def _read_source(
        self, source: Path, stage: Path, *, limits: dict[str, int], timeout: float
    ) -> dict[str, Any]:
        """校验清单与全部图片，把图片放进暂存目录；不修改角色目录。"""

        max_bytes = int(limits["import_max_bytes"])
        max_entries = int(limits["import_max_entries"])
        max_expanded = int(limits["import_max_expanded_bytes"])
        max_image_bytes = int(limits["image_max_bytes"])
        max_pixels = int(limits["image_max_pixels"])
        if (
            not source.is_file()
            or source.stat().st_size <= 0
            or source.stat().st_size > max_bytes
        ):
            raise ValueError("导入文件为空或超过配置的压缩/JSON 字节限制")
        archive: zipfile.ZipFile | None = None
        stage.mkdir(parents=True, exist_ok=False)
        try:
            manifest, members, archive = await asyncio.to_thread(
                package.read_package, source, max_bytes, max_entries, max_expanded
            )
            if not isinstance(manifest, dict) or manifest.get("schema_version") != 1:
                raise ValueError("清单必须是 schema_version 为 1 的 JSON 对象。")
            pack_id = package.text(manifest.get("pack_id"), "pack_id", 128)
            pack_version = package.text(
                manifest.get("pack_version"), "pack_version", 128
            )
            pools_raw = manifest.get("pools")
            characters_raw = manifest.get("characters")
            if not isinstance(pools_raw, list) or not isinstance(characters_raw, list):
                raise InvalidInputError("清单必须包含 pools 与 characters 数组。")
            if len(pools_raw) + len(characters_raw) > max_entries:
                raise ValueError("目录项目数超import_max_entries")

            pool_rows, pool_ids, pool_errors = package.validate_pools(pools_raw)
            duplicate_ids = package.duplicate_character_ids(characters_raw)
            expanded_bytes = sum(item.file_size for item in members.values())
            if expanded_bytes > max_expanded:
                raise ValueError("ZIP 解压总大小超过限制")
            planned_characters: list[dict[str, Any]] = []
            image_total = 0
            fetcher = _SafeImageFetcher(
                max_image_bytes=max_image_bytes, timeout=timeout
            )
            try:
                for index, raw in enumerate(characters_raw):
                    try:
                        character = package.validate_character(raw, duplicate_ids)
                        image_plans: list[dict[str, Any]] = []
                        for image in character.pop("_images_raw"):
                            if image.get("source_url"):
                                payload, final_url, response_mime = await fetcher.fetch(
                                    str(image["source_url"])
                                )
                                source_description = {"source_url": final_url}
                            else:
                                relative = image.get("path", image.get("relative_path"))
                                member_name = package.zip_image_path(relative, members)
                                if archive is None:
                                    raise ValueError(
                                        "JSON 素材包的图片必须提供 source_url"
                                    )
                                info = members[member_name]
                                if info.file_size > max_image_bytes:
                                    raise ValueError("图片文件超过 image_max_bytes")
                                payload = await asyncio.to_thread(
                                    _read_archive_image, archive, info, max_image_bytes
                                )
                                if (
                                    len(payload) != info.file_size
                                    or len(payload) > max_image_bytes
                                ):
                                    raise ValueError(
                                        "图片读取大小ZIP 清单不一致或超出限制"
                                    )
                                source_description = {"path": member_name}
                            if archive is None or "source_url" in source_description:
                                expanded_bytes += len(payload)
                            if expanded_bytes > max_expanded:
                                raise ValueError(
                                    "下载素材展开后超import_max_expanded_bytes"
                                )
                            digest = hashlib.sha256(payload).hexdigest()
                            declared_hash = image.get("sha256")
                            if declared_hash is not None and (
                                not isinstance(declared_hash, str)
                                or not _HASH.fullmatch(declared_hash)
                                or declared_hash != digest
                            ):
                                raise ValueError(
                                    "素材 SHA-256 缺失格式正确性或与内容不匹配"
                                )
                            (
                                width,
                                height,
                                extension,
                                mime_type,
                            ) = await asyncio.to_thread(
                                inspect_image, payload, max_pixels
                            )
                            declared_mime = image.get("mime_type")
                            if declared_mime is not None and not _mime_matches(
                                declared_mime, mime_type
                            ):
                                raise ValueError("图片声明的格式与实际内容不符")
                            if image.get("source_url") and not _mime_matches(
                                response_mime, mime_type
                            ):
                                raise ValueError("图片网址返回的格式与实际内容不符")
                            for key, actual in (
                                ("width", width),
                                ("height", height),
                                ("bytes", len(payload)),
                            ):
                                if image.get(key) is not None and (
                                    isinstance(image[key], bool)
                                    or int(image[key]) != actual
                                ):
                                    raise ValueError(f"素材 {key} 与实际内容不匹配")
                            staged = stage / "images" / f"{digest}.{extension}"
                            if not staged.exists():
                                await asyncio.to_thread(write_content, staged, payload)
                            image_plans.append(
                                {
                                    "sha256": digest,
                                    "width": width,
                                    "height": height,
                                    "bytes": len(payload),
                                    "mime_type": mime_type,
                                    "extension": extension,
                                    **source_description,
                                }
                            )
                            image_total += 1
                        if character["enabled"] and not image_plans:
                            raise ValueError(
                                "没有可用图片的角色必disabled；待补档案可保留"
                            )
                        character["images"] = image_plans
                        character["unresolved_pool_ids"] = [
                            pool_id
                            for pool_id in character["pool_ids"]
                            if pool_id not in pool_ids
                            and not await asyncio.to_thread(self._pool_exists, pool_id)
                        ]
                        character["_index"] = index
                        planned_characters.append(character)
                    except Exception as exc:  # noqa: BLE001 - 单条角色预检隔离，错误随结果返回
                        planned_characters.append(
                            {
                                "_index": index,
                                "id": raw.get("id") if isinstance(raw, dict) else None,
                                "name": raw.get("name")
                                if isinstance(raw, dict)
                                else None,
                                "status": "invalid",
                                "errors": [str(exc)],
                            }
                        )
            finally:
                await fetcher.close()

            await asyncio.to_thread(
                self._compare_import, planned_characters, pool_rows, pool_errors
            )
            plan = {
                "schema_version": 1,
                "pack_id": pack_id,
                "pack_version": pack_version,
                "pools": pool_rows,
                "characters": planned_characters,
                "image_count": image_total,
            }
            for item in planned_characters:
                if item.get("valid"):
                    item["_pack_id"] = pack_id
                    item["_pack_version"] = pack_version
            return plan
        finally:
            if archive is not None:
                await asyncio.to_thread(archive.close)

    def _compare_import(self, planned_characters, pool_rows, pool_errors):
        with self.storage.read() as db:
            for item in planned_characters:
                if item.get("status") == "invalid":
                    continue
                row = db.execute(
                    "SELECT revision,deleted_at FROM characters WHERE id=?",
                    (item["id"],),
                ).fetchone()
                item["status"] = "conflict" if row is not None else "new"
                item["existing_revision"] = int(row["revision"]) if row else 0
                item["deleted_id"] = bool(row and row["deleted_at"] is not None)
                if item["deleted_id"]:
                    item["status"] = "blocked_deleted_id"
                if row:
                    current = db.execute(
                        "SELECT name,aliases_json,gender,enabled FROM characters WHERE id=?",
                        (item["id"],),
                    ).fetchone()
                    old_pools = [
                        str(value[0])
                        for value in db.execute(
                            "SELECT pool_id FROM pool_members WHERE character_id=? ORDER BY pool_id",
                            (item["id"],),
                        ).fetchall()
                    ]
                    old_images = [
                        str(value[0])
                        for value in db.execute(
                            "SELECT media_hash FROM character_images WHERE character_id=? ORDER BY ordinal,media_hash",
                            (item["id"],),
                        ).fetchall()
                    ]
                    item["existing"] = {
                        "name": current["name"],
                        "aliases": json.loads(current["aliases_json"]),
                        "gender": current["gender"],
                        "enabled": bool(current["enabled"]),
                        "pool_ids": old_pools,
                        "image_hashes": old_images,
                    }
                    item["diff"] = {
                        "name": {"before": current["name"], "after": item["name"]},
                        "aliases": {
                            "before": json.loads(current["aliases_json"]),
                            "after": item["aliases"],
                        },
                        "gender": {
                            "before": current["gender"],
                            "after": item["gender"],
                        },
                        "enabled": {
                            "before": bool(current["enabled"]),
                            "after": item["enabled"],
                        },
                        "pool_ids": {"before": old_pools, "after": item["pool_ids"]},
                    }
                item["valid"] = True
            for pool in pool_rows:
                if pool["id"] in pool_errors:
                    continue
                row = db.execute(
                    "SELECT mode,deleted_at,revision FROM pools WHERE id=?",
                    (pool["id"],),
                ).fetchone()
                pool["status"] = "conflict" if row else "new"
                pool["existing_mode"] = row["mode"] if row else None
                pool["deleted_id"] = bool(row and row["deleted_at"] is not None)
                if pool["deleted_id"] or (row and row["mode"] != pool["mode"]):
                    pool["status"] = "blocked_conflict"
            for pool in pool_rows:
                if pool["id"] in pool_errors:
                    pool["status"] = "invalid"
                    pool["errors"] = [pool_errors[pool["id"]]]

            for item in planned_characters:
                if item.get("valid"):
                    expected_mode = (
                        "wife"
                        if item["gender"] == "female"
                        else "husband"
                        if item["gender"] == "male"
                        else None
                    )
                    unresolved = []
                    for pool_id in item["pool_ids"]:
                        imported_pool = next(
                            (pool for pool in pool_rows if pool["id"] == pool_id), None
                        )
                        if imported_pool:
                            if imported_pool.get("status") == "invalid" or (
                                expected_mode and imported_pool["mode"] != expected_mode
                            ):
                                unresolved.append(pool_id)
                            continue
                        existing_pool = db.execute(
                            "SELECT mode,deleted_at FROM pools WHERE id=?",
                            (pool_id,),
                        ).fetchone()
                        if (
                            existing_pool is None
                            or existing_pool["deleted_at"] is not None
                            or (
                                expected_mode and existing_pool["mode"] != expected_mode
                            )
                        ):
                            unresolved.append(pool_id)
                    item["unresolved_pool_ids"] = unresolved
                    item["status_before_commit"] = item.pop("status")
                    item.pop("deleted_id", None)

    def commit(
        self,
        context: PlanContext,
        plan: dict[str, Any],
        choices: Mapping[str, Any],
    ) -> PlanOutcome:
        """逐角色提交，每个角色一个事务；中断后再次提交会跳过已完成的角色。"""

        conflicts = choices.get("conflicts", {})
        if (
            not isinstance(conflicts, dict)
            or len(conflicts) > 5000
            or any(value not in {"skip", "update"} for value in conflicts.values())
        ):
            raise ValueError("conflicts 必须是角色 ID 到 skip 或 update 的映射。")
        image_strategy = choices.get("image_strategy", "append")
        if image_strategy not in {"append", "replace"}:
            raise ValueError("image_strategy 只能是 append 或 replace。")
        results = context.progress
        # 角色池只在不存在时新建；已有角色池及其成员属于管理员。
        for pool in plan["pools"]:
            if pool.get("status") in {"invalid", "blocked_conflict"}:
                continue
            key = f"pool:{pool['id']}"
            with self.storage.transaction() as db:
                if seed_pool(db, pool["id"], pool["name"], pool["mode"], builtin=False):
                    results[key] = {"status": "created"}
                else:
                    results.setdefault(key, {"status": "kept_existing"})
                context.save_progress(db)
        for item in plan["characters"]:
            character_id = item.get("id")
            if not item.get("valid"):
                results[f"character:{item.get('_index')}"] = {
                    "id": character_id,
                    "status": "invalid",
                    "errors": item.get("errors", []),
                }
                continue
            key = f"character:{character_id}"
            if key in results:
                continue
            before = item.get("status_before_commit")
            if before == "blocked_deleted_id":
                results[key] = {"id": character_id, "status": "blocked_deleted_id"}
            elif before == "conflict" and conflicts.get(character_id) != "update":
                results[key] = {"id": character_id, "status": "skipped"}
            else:
                try:
                    self._commit_character(context, item, image_strategy)
                except StorageError as exc:
                    results[key] = {
                        "id": character_id,
                        "status": "revision_conflict",
                        "message": str(exc),
                    }
        counts = self._result_summary(plan, results)
        return PlanOutcome(
            {**counts, "results": results},
            AuditEntry(
                "catalog.import",
                "catalog",
                plan["pack_id"],
                {"pack_version": plan["pack_version"], **counts},
            ),
        )

    def _commit_character(
        self, context: PlanContext, item: dict[str, Any], image_strategy: str
    ) -> None:
        character_id = item["id"]
        provenance = {
            **item.get("provenance", {}),
            "import_pack": {
                "pack_id": item.get("_pack_id"),
                "pack_version": item.get("_pack_version"),
            },
            "import_image_sources": [
                {
                    key: image[key]
                    for key in ("sha256", "source_url", "path")
                    if key in image
                }
                for image in item["images"]
            ],
        }
        with self.storage.transaction() as db:
            for image in item["images"]:
                store_media(
                    db,
                    self.media_root,
                    self._media_item(context.stage, image),
                    context.now,
                )
            written = write_character(
                db,
                CharacterEntry(
                    id=character_id,
                    name=item["name"],
                    gender=item["gender"],
                    enabled=item["enabled"],
                    aliases=item["aliases"],
                    provenance=provenance,
                    image_hashes=[image["sha256"] for image in item["images"]],
                    pool_ids=item["pool_ids"],
                ),
                expected_revision=int(item.get("existing_revision", 0)),
                images="append" if image_strategy == "append" else "replace",
                pools="match",
            )
            context.progress[f"character:{character_id}"] = {
                "id": character_id,
                "status": "created" if written.created else "updated",
                "revision": written.revision,
                "images": len(written.image_hashes),
                "joined_pools": list(written.joined_pools),
                "removed_pools": list(written.removed_pools),
                "unresolved_pool_ids": list(written.unresolved_pools),
            }
            context.save_progress(db)

    @staticmethod
    def _media_item(stage: Path, image: dict[str, Any]) -> MediaItem:
        staged = stage / "images" / f"{image['sha256']}.{image['extension']}"
        if not staged.is_file():
            raise StorageError("角色素材暂存文件缺失，请重新预检。")
        return MediaItem(
            digest=image["sha256"],
            extension=image["extension"],
            mime_type=image["mime_type"],
            byte_size=image["bytes"],
            width=image["width"],
            height=image["height"],
            load=staged.read_bytes,
            source_url=image.get("source_url"),
        )

    def _pool_exists(self, pool_id: str) -> bool:
        with self.storage.read() as db:
            return (
                db.execute(
                    "SELECT 1 FROM pools WHERE id=? AND deleted_at IS NULL", (pool_id,)
                ).fetchone()
                is not None
            )

    @staticmethod
    def _summary(plan: dict[str, Any]) -> dict[str, int]:
        chars = plan["characters"]
        pools = plan["pools"]
        return {
            "characters_total": len(chars),
            "characters_valid": sum(bool(item.get("valid")) for item in chars),
            "characters_invalid": sum(not item.get("valid") for item in chars),
            "characters_conflict": sum(
                item.get("status_before_commit") == "conflict" for item in chars
            ),
            "pools_total": len(pools),
            "pools_invalid": sum(item.get("status") == "invalid" for item in pools),
            "images_staged": int(plan["image_count"]),
        }

    @staticmethod
    def _public_items(plan: dict[str, Any]) -> dict[str, Any]:
        return {
            "pools": [
                {key: value for key, value in pool.items() if not key.startswith("_")}
                for pool in plan["pools"]
            ],
            "characters": [
                {
                    key: value
                    for key, value in item.items()
                    if not key.startswith("_") or key == "status_before_commit"
                }
                for item in plan["characters"]
            ],
        }

    @staticmethod
    def _result_summary(
        plan: dict[str, Any], results: dict[str, Any]
    ) -> dict[str, int]:
        statuses = [item.get("status") for item in results.values()]
        return {
            "created": statuses.count("created"),
            "updated": statuses.count("updated"),
            "skipped": statuses.count("skipped"),
            "conflicts": statuses.count("revision_conflict")
            + statuses.count("blocked_deleted_id"),
            "invalid": statuses.count("invalid"),
            "pools_created": sum(
                key.startswith("pool:") and value.get("status") == "created"
                for key, value in results.items()
            ),
        }
