"""角色、角色池与图片的查询，以及图片上传。"""

from __future__ import annotations

import asyncio
import base64
import functools
import io
import time
from pathlib import Path

from astrbot.api.web import request
from PIL import Image, ImageOps

from .base import ApiError, Resource, Route, endpoint, saved_upload

_MAX_UPLOAD_BYTES = 12 * 1024 * 1024


class CatalogRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("catalog/characters", self.characters, "GET", "List characters"),
            ("catalog/character", self.character, "GET", "Read a character by ID"),
            ("catalog/pools", self.pools, "GET", "List character pools"),
            ("catalog/media", self.upload, "POST", "Upload a character image"),
            ("catalog/media/<media_hash>", self.media, "GET", "Preview an image"),
        ]

    @endpoint
    async def characters(self):
        return await asyncio.to_thread(
            self.app.catalog.list_characters,
            query=str(request.query.get("q") or ""),
            pool_id=str(request.query.get("pool") or ""),
            gender=str(request.query.get("gender") or ""),
            status=str(request.query.get("status") or ""),
            **self.page(),
        )

    @endpoint
    async def character(self):
        character_id = self.query_text("id")
        if character_id is None:
            raise ValueError("角色 ID 不能为空。")
        data = await asyncio.to_thread(self.app.catalog.get_character, character_id)
        if data is None:
            raise ApiError("NOT_FOUND", "角色不存在。", 404)
        return data

    @endpoint
    async def pools(self):
        return await asyncio.to_thread(self.app.catalog.list_pools)

    @endpoint
    async def upload(self):
        # 只登记图片，不改动角色；未被角色引用的图片由每日清理删除。
        incoming = self.storage.database_path.parent / "staging" / "incoming"
        async with saved_upload(incoming, "请选择图片文件。") as (path, _filename):
            payload = await asyncio.to_thread(read_limited, path)
            return await asyncio.to_thread(
                self.app.catalog.upload_media, payload, now=int(time.time())
            )

    @endpoint
    async def media(self, media_hash: str):
        size = self.query_integer("size", 1600, 64, 1600)
        found = await asyncio.to_thread(self.app.catalog.get_media, media_hash)
        if found is None:
            raise ApiError("NOT_FOUND", "图片不存在。", 404)
        path, _mime_type = found
        try:
            src = await asyncio.to_thread(
                _encoded_preview, str(path), path.stat().st_mtime_ns, size
            )
        except (OSError, Image.DecompressionBombError) as exc:
            raise ApiError("INVALID_IMAGE", "图片无法预览。", 422) from exc
        return {"src": src}


def read_limited(path: Path) -> bytes:
    """多读一个字节，让后续校验能识别超限的文件。"""

    with path.open("rb") as stream:
        return stream.read(_MAX_UPLOAD_BYTES + 1)


# 角色列表一页上百张封面：小尺寸缩略图按文件与尺寸缓存，并用 WebP 减小体积。
@functools.lru_cache(maxsize=512)
def _encoded_preview(path: str, mtime_ns: int, size: int) -> str:
    del mtime_ns  # 仅参与缓存键：文件被替换后重新生成
    return encode_thumbnail(Path(path), size, webp=size < 1600)


def encode_thumbnail(path: Path, size: int, *, webp: bool) -> str:
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source)
        image.thumbnail((size, size), Image.Resampling.LANCZOS)
        if image.mode not in ("RGB", "RGBA"):
            image = image.convert("RGBA")
        output = io.BytesIO()
        if webp:
            image.save(output, format="WEBP", quality=82, method=4)
        else:
            image.save(output, format="PNG", optimize=True)
    mime = "image/webp" if webp else "image/png"
    return f"data:{mime};base64," + base64.b64encode(output.getvalue()).decode("ascii")
