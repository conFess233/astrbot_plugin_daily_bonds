"""备份列表、升级记录，以及导出与备份文件的下载。"""

from __future__ import annotations

import asyncio

from .base import ApiError, FileReply, Resource, Route, endpoint


class BackupRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("backups", self.list, "GET", "List database backups and upgrade reports"),
            (
                "backups/downloads/<job_id>",
                self.download,
                "GET",
                "Download an export or backup",
            ),
        ]

    @endpoint
    async def list(self):
        return await asyncio.to_thread(self.app.migration.overview)

    @endpoint
    async def download(self, job_id: str):
        found = await asyncio.to_thread(
            self.app.maintenance.get_artifact, job_id, actor=self.actor
        )
        if found is None:
            raise ApiError("NOT_FOUND", "文件不存在、已过期或不属于当前用户。", 404)
        path, filename = found
        return FileReply(path, filename, "application/zip")
