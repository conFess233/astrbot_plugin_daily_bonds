"""``service_protocol`` 中两个服务的实现：在线程中读库，返回可直接转成 JSON 的数据。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from .bonds_query import BondsQuery
from .catalog.admin import CatalogAdminService
from .storage import SQLiteStorage


class BondsQueryProvider:
    def __init__(self, storage: SQLiteStorage) -> None:
        self.query = BondsQuery(storage)

    async def get_bonds(
        self, platform_id: str, self_id: str, group_id: str, user_id: str
    ) -> dict[str, Any]:
        return await asyncio.to_thread(
            self._bonds, (platform_id, self_id, group_id), str(user_id)
        )

    def _bonds(self, group: tuple[str, str, str], user_id: str) -> dict[str, Any]:
        view = self.query.open(*group, int(time.time()))
        status = self.query.member_status(view, user_id) if view else None
        if view is None or status is None or view.period is None:
            return {}
        keys = (
            "name",
            "subject_kind",
            "subject_id",
            "source",
            "protected",
            "streak",
            "mutual",
        )
        return {
            "user_id": user_id,
            "name": view.names[user_id],
            "resets_at": int(view.period["ends_at"]),
            "bonds": [
                {"mode": item["mode"], **{key: relation[key] for key in keys}}
                for item in status["modes"]
                for relation in item["relationships"]
            ],
        }

    async def get_intimacy(
        self,
        platform_id: str,
        self_id: str,
        group_id: str,
        source_id: str,
        target_id: str,
    ) -> dict[str, int]:
        return await asyncio.to_thread(
            self._intimacy,
            (platform_id, self_id, group_id),
            str(source_id),
            str(target_id),
        )

    def _intimacy(
        self, group: tuple[str, str, str], source_id: str, target_id: str
    ) -> dict[str, int]:
        view = self.query.open(*group, int(time.time()))
        if view is None or not {source_id, target_id} <= set(view.names):
            return {}
        pair = self.query.statistics.pair_intimacy(view.scope_id, source_id, target_id)
        return {
            "source_to_target": pair["forward_score"],
            "target_to_source": pair["reverse_score"],
        }

    async def get_ranking(
        self,
        platform_id: str,
        self_id: str,
        group_id: str,
        kind: str = "intimacy",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        if kind not in {"intimacy", "activity"}:
            raise ValueError("kind 只能是 intimacy 或 activity。")
        return await asyncio.to_thread(
            self._ranking,
            (platform_id, self_id, group_id),
            kind,
            max(1, min(int(limit), 50)),
        )

    def _ranking(
        self, group: tuple[str, str, str], kind: str, limit: int
    ) -> list[dict[str, Any]]:
        view = self.query.open(*group, int(time.time()))
        if view is None:
            return []
        if kind == "activity":
            return self.query.activity_ranking(view, limit)
        return self.query.intimacy_ranking(view, limit)


class CharacterCatalogProvider:
    def __init__(self, catalog: CatalogAdminService) -> None:
        self.catalog = catalog

    async def list_pools(self) -> list[dict[str, Any]]:
        return [
            {key: pool[key] for key in ("id", "name", "mode", "character_count")}
            for pool in await asyncio.to_thread(self.catalog.list_pools)
        ]

    async def search_characters(
        self, keyword: str, pool: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        return await asyncio.to_thread(
            self._search, str(keyword), pool, max(1, min(int(limit), 100))
        )

    def _search(
        self, keyword: str, pool: str | None, limit: int
    ) -> list[dict[str, Any]]:
        pool_id = ""
        if pool:
            found = [
                item["id"]
                for item in self.catalog.list_pools()
                if pool in (item["id"], item["name"])
            ]
            if not found:
                return []
            pool_id = found[0]
        page = self.catalog.list_characters(
            query=keyword, pool_id=pool_id, limit=limit, status="enabled"
        )
        keys = ("id", "name", "aliases", "gender", "pool_ids", "image_count")
        return [{key: item[key] for key in keys} for item in page["items"]]

    async def get_character(self, character_id: str) -> dict[str, Any] | None:
        return await asyncio.to_thread(self._character, str(character_id))

    def _character(self, character_id: str) -> dict[str, Any] | None:
        item = self.catalog.get_character(character_id)
        if item is None or not item["enabled"]:
            return None
        files = (
            self.catalog.get_media(image["media_hash"]) for image in item["images"]
        )
        return {
            **{key: item[key] for key in ("id", "name", "aliases", "gender", "pools")},
            "images": [str(found[0]) for found in files if found],
        }
