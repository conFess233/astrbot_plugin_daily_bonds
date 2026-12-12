"""批量传图的草稿：建立批次、上传与核对图片。导入由 plans 提交。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from astrbot.api.web import request
from PIL import Image

from ...models.errors import StorageError
from .base import ApiError, Resource, Route, endpoint, saved_upload
from .catalog import encode_thumbnail, read_limited

_PREFIX = "catalog/batches"


class BatchRoutes(Resource):
    def __init__(self, app: Any) -> None:
        super().__init__(app)
        self._previews = asyncio.Semaphore(2)

    def routes(self) -> list[Route]:
        return [
            (_PREFIX, self.list, "GET", "List image batches and defaults"),
            (_PREFIX, self.create, "POST", "Create an image batch"),
            (f"{_PREFIX}/<job_id>", self.read, "GET", "Read an image batch"),
            (f"{_PREFIX}/<job_id>", self.update, "POST", "Edit an image batch"),
            (
                f"{_PREFIX}/<job_id>/images",
                self.upload,
                "POST",
                "Upload one batch image",
            ),
            (
                f"{_PREFIX}/<job_id>/failures",
                self.record_failure,
                "POST",
                "Record an image that failed to upload",
            ),
            (
                f"{_PREFIX}/<job_id>/images/<row_id>",
                self.preview,
                "GET",
                "Preview one batch image",
            ),
        ]

    async def _call(self, method: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        return await asyncio.to_thread(
            getattr(self.app.batch_images, method),
            *args,
            actor=self.actor,
            now=int(time.time()),
            **kwargs,
        )

    @endpoint
    async def list(self):
        return await asyncio.to_thread(self._options, self.actor)

    def _options(self, actor: str) -> dict[str, Any]:
        config, revision = self.storage.get_settings()
        jobs = self.app.batch_images.list_jobs(actor=actor, now=int(time.time()))
        return {
            "settings": config["batch_import"],
            "revision": revision,
            "jobs": [
                {
                    "job_id": job["job_id"],
                    "created_at": job["created_at"],
                    "expires_at": job["expires_at"],
                    "count": len(job["items"]),
                }
                for job in jobs
                if any(item["status"] in {"pending", "failed"} for item in job["items"])
            ],
            "pools": self.app.catalog.list_pools(),
            "limits": config["resources"],
        }

    @endpoint
    async def create(self):
        payload = await self.body()
        config, _revision = await asyncio.to_thread(self.storage.get_settings)
        return await self._call(
            "create",
            settings=payload.get("settings", config["batch_import"]),
            limits=config["resources"],
        )

    @endpoint
    async def read(self, job_id: str):
        return await self._call("refresh", job_id)

    @endpoint
    async def update(self, job_id: str):
        payload = await self.body()
        return await self._call(
            "update",
            job_id,
            items=payload.get("items"),
            settings=payload.get("settings"),
        )

    @endpoint
    async def record_failure(self, job_id: str):
        payload = await self.body()
        return await self._failed(
            job_id,
            payload.get("filename"),
            payload.get("error"),
            payload.get("relative_path", ""),
        )

    async def _failed(
        self, job_id: str, filename: Any, error: Any, relative_path: Any
    ) -> dict[str, Any]:
        job = await self._call(
            "record_failure", job_id, filename, error, relative_path=relative_path
        )
        return {"job_id": job["job_id"], "item": job["items"][-1]}

    @endpoint
    async def upload(self, job_id: str):
        # 先确认批次属于当前管理员，再接收文件内容。
        await self._call("get", job_id)
        relative_path = request.query.get("relative_path", "")
        filename = "未命名图片"
        incoming = self.storage.database_path.parent / "staging" / "incoming"
        try:
            async with saved_upload(incoming, "请选择图片文件。") as (path, uploaded):
                filename = uploaded or filename
                payload = await asyncio.to_thread(read_limited, path)
                job = await self._call(
                    "add_image", job_id, filename, payload, relative_path=relative_path
                )
        except (
            ApiError,
            ValueError,
            TypeError,
            StorageError,
            OSError,
            Image.DecompressionBombError,
        ) as exc:
            # 单张失败记入草稿，同批其他图片不受影响。
            return await self._failed(job_id, filename, str(exc), relative_path)
        return {"job_id": job["job_id"], "item": job["items"][-1]}

    @endpoint
    async def preview(self, job_id: str, row_id: str):
        image = await self._call("get_image", job_id, row_id)
        if image is None:
            raise ApiError("NOT_FOUND", "暂存图片不存在或已过期。", 404)
        async with self._previews:
            try:
                src = await asyncio.to_thread(
                    encode_thumbnail, image[0], 320, webp=False
                )
            except (OSError, Image.DecompressionBombError) as exc:
                raise ApiError("INVALID_IMAGE", "图片无法预览。", 422) from exc
        return {"src": src}
