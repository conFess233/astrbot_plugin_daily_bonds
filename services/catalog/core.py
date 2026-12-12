"""静态角色目录导入与受信任来源的素材校验下载。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

try:
    import aiohttp
except (
    ModuleNotFoundError
):  # Keep local image validation usable without the optional downloader runtime.
    aiohttp = None  # type: ignore[assignment]

from ...models.errors import StorageError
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
from .ingest import (
    PROVENANCE_KEYS,
    CharacterEntry,
    MediaItem,
    inspect_image,
    join_matching_pools,
    seed_character,
    seed_pool,
    store_media,
    write_baseline,
)


def load_catalog_directory(root: Path) -> dict[str, Any]:
    """Read the packaged one-file-per-entity catalog."""

    metadata = json.loads((root / "catalog.json").read_text(encoding="utf-8"))
    packs = [
        metadata,
        *(
            json.loads(path.read_text(encoding="utf-8"))
            for path in sorted(root.glob("*-catalog.json"))
        ),
    ]
    characters = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((root / "characters").glob("*.json"))
    ]
    pools = [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted((root / "pools").glob("*.json"))
    ]
    if (
        not characters
        or not pools
        or len({item.get("id") for item in characters}) != len(characters)
        or len({item.get("id") for item in pools}) != len(pools)
    ):
        raise StorageError("内置角色目录为空或包含重复 ID。")
    memberships: dict[str, list[str]] = {item["id"]: [] for item in characters}
    for pool in pools:
        for character_id in pool.get("character_ids", []):
            if character_id not in memberships:
                raise StorageError(f"角色池引用了不存在的角色：{character_id}")
            memberships[character_id].append(pool["id"])
    return {
        **metadata,
        "packs": packs,
        "characters": [
            dict(item, pool_ids=memberships[item["id"]]) for item in characters
        ],
        "pools": pools,
    }


@dataclass(frozen=True, slots=True)
class DownloadReport:
    """一轮素材下载的结果摘要。"""

    downloaded: int
    already_present: int
    unavailable: tuple[str, ...]


class CatalogService:
    """将静态角色身份与按内容寻址的本地图像写入插件数据目录。"""

    def __init__(
        self, storage: SQLiteStorage, manifest_path: Path, media_root: Path
    ) -> None:
        self.storage = storage
        self.manifest_path = manifest_path
        self.media_root = media_root
        self._manifest: dict[str, Any] | None = None

    def seed_builtin_catalog(self, now: int) -> tuple[int, int]:
        """插入缺失的内置角色和池；已存在的管理员数据绝不覆盖。"""

        manifest = self._load_manifest()
        pools = manifest.get("pools")
        characters = manifest.get("characters")
        packs = manifest.get("packs", [])
        if (
            not isinstance(pools, list)
            or not isinstance(characters, list)
            or not isinstance(packs, list)
            or not packs
            or any(
                not isinstance(pack, dict)
                or not isinstance(pack.get("pack_id"), str)
                or not isinstance(pack.get("pack_version"), str)
                for pack in packs
            )
        ):
            raise StorageError("内置角色清单格式无效。")
        added_characters = 0
        with self.storage.transaction() as db:
            inserted_pools: set[str] = set()
            for pool in pools:
                if pool.get("mode") not in {"wife", "husband"}:
                    raise StorageError(f"无效的内置角色池：{pool.get('id')}")
                if seed_pool(db, pool["id"], pool["name"], pool["mode"], builtin=True):
                    inserted_pools.add(pool["id"])
                write_baseline(db, "pool", pool, "bundled", now, overwrite=False)
            for character in characters:
                self._validate_character(character)
                inserted = seed_character(
                    db,
                    CharacterEntry(
                        id=character["id"],
                        name=character["name"],
                        gender=character["gender"],
                        enabled=character["enabled"],
                        aliases=character.get("aliases", []),
                        provenance={key: character.get(key) for key in PROVENANCE_KEYS},
                    ),
                )
                added_characters += int(inserted)
                write_baseline(
                    db, "character", character, "bundled", now, overwrite=False
                )
                # 管理员移出过的归属不恢复：只处理新角色，或刚插入的新卡池。
                join_matching_pools(
                    db,
                    character["id"],
                    character["gender"],
                    [
                        pool_id
                        for pool_id in character.get("pool_ids", [])
                        if inserted or pool_id in inserted_pools
                    ],
                )
            for pack in packs:
                pack_id, version = pack["pack_id"], pack["pack_version"]
                db.execute(
                    """INSERT INTO catalog_packs(pack_id,pack_version,installed_at) VALUES(?,?,?)
                              ON CONFLICT(pack_id) DO UPDATE SET pack_version=excluded.pack_version,installed_at=excluded.installed_at
                              WHERE catalog_packs.pack_version<>excluded.pack_version""",
                    (pack_id, version, now),
                )
        return added_characters, len(inserted_pools)

    def plan_kinds(self) -> list[PlanKind]:
        return [
            PlanKind("catalog.fetch_images", self.prepare_fetch, run=self.fetch_images)
        ]

    def prepare_fetch(
        self, _context: PlanContext, _params: Mapping[str, Any]
    ) -> PlanDraft:
        """管理员手动补下内置角色缺少的图片；自建角色的图片只能自己上传。"""

        jobs = self._missing_builtin_images(refill=True)
        if not jobs:
            raise ValueError(
                "内置角色的图片都已就绪。仍缺图片的是自建角色或清单没有提供图片的角色，请手动上传。"
            )
        size = sum(int(spec["bytes"]) for _character_id, spec in jobs)
        return PlanDraft(
            summary=summarize(
                "补下内置角色图片",
                changes=[
                    change("缺少图片的角色", len({job[0] for job in jobs}), 0),
                    change("待下载图片", len(jobs), 0),
                ],
                notes=[f"共约 {size / 1048576:.1f} MB，从图片原始来源下载并核对内容。"],
            ),
            data={},
        )

    async def fetch_images(
        self, _context: PlanContext, _data: dict[str, Any], _choices: Mapping[str, Any]
    ) -> PlanOutcome:
        settings, _ = await asyncio.to_thread(self.storage.get_settings)
        resources = settings["resources"]
        report = await self.download_builtin_images(
            timeout_seconds=resources["http_timeout_seconds"],
            max_bytes=resources["image_max_bytes"],
            max_pixels=resources["image_max_pixels"],
            concurrency=resources["download_concurrency"],
            refill=True,
        )
        result = {"downloaded": report.downloaded, "failed": len(report.unavailable)}
        return PlanOutcome(
            result,
            AuditEntry("fetch_images", "catalog", "builtin", result),
        )

    async def download_builtin_images(
        self,
        *,
        refill: bool = False,
        timeout_seconds: float,
        max_bytes: int,
        max_pixels: int,
        concurrency: int,
    ) -> DownloadReport:
        """下载缺失图像，校验 URL、体积、SHA-256、格式、像素及清单尺寸。"""

        if aiohttp is None:
            raise StorageError(
                "下载内置图片需要安装 requirements.txt 中声明的 aiohttp。"
            )
        jobs = await asyncio.to_thread(self._missing_builtin_images, refill)
        if not jobs:
            return DownloadReport(0, 0, ())
        semaphore = asyncio.Semaphore(max(1, concurrency))
        timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        from .safe_fetch import _PublicResolver

        connector = aiohttp.TCPConnector(
            resolver=_PublicResolver(), use_dns_cache=False, limit=max(1, concurrency)
        )
        downloaded = 0
        already_present = 0
        failures: list[str] = []
        async with aiohttp.ClientSession(
            timeout=timeout,
            connector=connector,
            raise_for_status=False,
            trust_env=False,
        ) as session:

            async def run_one(
                character_id: str, spec: dict[str, Any]
            ) -> tuple[str, str | None]:
                async with semaphore:
                    try:
                        saved = await self._download_one(
                            session, character_id, spec, max_bytes, max_pixels
                        )
                        return ("downloaded" if saved else "present", None)
                    except Exception as exc:  # noqa: BLE001 - 单个角色下载隔离，失败计入结果
                        return "failed", f"{character_id}: {type(exc).__name__}: {exc}"

            results = await asyncio.gather(
                *(run_one(character_id, spec) for character_id, spec in jobs)
            )
        for status, error in results:
            if status == "downloaded":
                downloaded += 1
            elif status == "present":
                already_present += 1
            elif error:
                failures.append(error)
        return DownloadReport(downloaded, already_present, tuple(failures))

    def _missing_builtin_images(
        self, refill: bool = False
    ) -> list[tuple[str, dict[str, Any]]]:
        """清单中本地缺少的图片。

        管理员删除的角色、以及编辑过的角色中被移除的图片不再下载；``refill`` 时连同
        编辑过但已没有任何图片的角色一起补齐。
        """

        manifest = self._load_manifest()
        with self.storage.read() as db:
            revisions = {
                str(row["id"]): int(row["revision"])
                for row in db.execute(
                    "SELECT id,revision FROM characters WHERE deleted_at IS NULL"
                )
            }
            linked: dict[str, set[str]] = {}
            for row in db.execute(
                "SELECT character_id,media_hash FROM character_images"
            ):
                linked.setdefault(str(row["character_id"]), set()).add(
                    str(row["media_hash"])
                )
        jobs: list[tuple[str, dict[str, Any]]] = []
        for character in manifest["characters"]:
            character_id = character["id"]
            if character_id not in revisions:
                continue
            current = linked.get(character_id, set())
            wanted = revisions[character_id] == 1 or (refill and not current)
            for image in character.get("images", []):
                digest = image["sha256"]
                if (wanted or digest in current) and not self._image_is_available(
                    digest
                ):
                    jobs.append((character_id, image))
        return jobs

    def _load_manifest(self) -> dict[str, Any]:
        if self._manifest is None:
            self._manifest = load_catalog_directory(self.manifest_path)
        return self._manifest

    @staticmethod
    def _validate_character(character: dict[str, Any]) -> None:
        required = {"id", "name", "gender", "enabled", "pool_ids", "images"}
        if not required.issubset(character):
            raise StorageError("内置角色清单缺少必要字段。")
        if character["gender"] not in {"female", "male", "unspecified"}:
            raise StorageError(f"角色性别字段无效：{character['id']}")
        if (
            not isinstance(character["enabled"], bool)
            or not isinstance(character["pool_ids"], list)
            or not isinstance(character["images"], list)
        ):
            raise StorageError(f"角色字段类型无效：{character['id']}")
        for image in character["images"]:
            digest = image.get("sha256", "")
            if len(digest) != 64 or any(
                char not in "0123456789abcdef" for char in digest
            ):
                raise StorageError(f"角色图片摘要无效：{character['id']}")

    def _image_is_available(self, digest: str) -> bool:
        with self.storage.read() as db:
            row = db.execute(
                "SELECT relative_path FROM media_blobs WHERE hash=?", (digest,)
            ).fetchone()
        if row is None:
            return False
        candidate = (self.media_root / row["relative_path"]).resolve()
        root = self.media_root.resolve()
        if root not in candidate.parents:
            raise StorageError("图片相对路径越过媒体目录。")
        return candidate.is_file()

    async def _download_one(
        self,
        session: aiohttp.ClientSession,
        character_id: str,
        spec: dict[str, Any],
        max_bytes: int,
        max_pixels: int,
    ) -> bool:
        digest = spec["sha256"]
        if await asyncio.to_thread(self._image_is_available, digest):
            return False
        url = spec["source_url"]
        payload, final_url = await _fetch_limited(session, url, max_bytes)
        if hashlib.sha256(payload).hexdigest() != digest:
            raise StorageError("下载图片的 SHA-256 不匹配。")
        width, height, extension, mime_type = await asyncio.to_thread(
            inspect_image, payload, max_pixels
        )
        if width != int(spec["width"]) or height != int(spec["height"]):
            raise StorageError(
                f"图片尺寸与清单不符：预期 {spec['width']}x{spec['height']}，实际 {width}x{height}"
            )
        if int(spec["bytes"]) != len(payload):
            raise StorageError("下载图片的字节数与核验清单不符。")
        item = MediaItem(
            digest=digest,
            extension=extension,
            mime_type=mime_type,
            byte_size=len(payload),
            width=width,
            height=height,
            load=lambda: payload,
            source_url=final_url,
        )
        await asyncio.to_thread(self._record_download, character_id, item)
        return True

    def _record_download(self, character_id: str, item: MediaItem) -> None:
        with self.storage.transaction() as db:
            store_media(db, self.media_root, item, int(time.time()))
            db.execute(
                "INSERT OR IGNORE INTO character_images(character_id,media_hash,ordinal) VALUES(?,?,0)",
                (character_id, item.digest),
            )


async def _fetch_limited(
    session: aiohttp.ClientSession, initial_url: str, max_bytes: int
) -> tuple[bytes, str]:
    current = initial_url
    for _ in range(5):
        try:
            _validate_image_url(current)
        except ValueError as exc:
            raise StorageError(str(exc)) from exc
        async with session.get(current, allow_redirects=False) as response:
            if response.status in {301, 302, 303, 307, 308}:
                location = response.headers.get("Location")
                if not location:
                    raise StorageError("图片服务返回了不完整的重定向。")
                current = urljoin(current, location)
                continue
            if response.status != 200:
                raise StorageError(f"圖片下载 HTTP 状态异常：{response.status}")
            length = response.content_length
            if length is not None and length > max_bytes:
                raise StorageError("图片超过配置的体积上限。")
            chunks: list[bytes] = []
            received = 0
            async for chunk in response.content.iter_chunked(64 * 1024):
                received += len(chunk)
                if received > max_bytes:
                    raise StorageError("图片超过配置的体积上限。")
                chunks.append(chunk)
            return b"".join(chunks), current
    raise StorageError("图片重定向次数超过上限。")


def _validate_image_url(url: str) -> str:
    from .safe_fetch import _validate_public_url

    _validate_public_url(url)
    if urlparse(url).scheme != "https":
        raise ValueError("图片 URL 必须使用 HTTPS。")
    return url
