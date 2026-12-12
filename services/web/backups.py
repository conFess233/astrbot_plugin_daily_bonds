"""备份列表、校验与下载，升级记录，导出文件的下载，以及维护模式的查询与解除。"""

from __future__ import annotations

import asyncio
import time

from .base import ApiError, FileReply, Resource, Route, endpoint


class BackupRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("backups", self.list, "GET", "List backups and upgrade reports"),
            ("backups/files/<name>", self.file, "GET", "Download a backup"),
            ("backups/check", self.check, "POST", "Verify that a backup can restore"),
            ("backups/pause", self.pause, "GET", "Read the maintenance pause"),
            ("backups/resume", self.resume, "POST", "End the maintenance pause"),
            (
                "backups/downloads/<job_id>",
                self.download,
                "GET",
                "Download an exported character pack",
            ),
        ]

    @endpoint
    async def list(self):
        reports, backups = await asyncio.gather(
            asyncio.to_thread(self.app.migration.reports),
            asyncio.to_thread(self.app.maintenance.store.list),
        )
        return {
            "reports": reports,
            "backups": backups,
            "pause": self.app.pause.status(),
        }

    @endpoint
    async def file(self, name: str):
        path = await asyncio.to_thread(self.app.maintenance.store.path, name)
        if path is None:
            raise ApiError("NOT_FOUND", "备份不存在或已被清理。", 404)
        kind = "application/zip" if path.suffix == ".zip" else "application/vnd.sqlite3"
        return FileReply(path, f"daily-bonds-{name}", kind)

    @endpoint
    async def check(self):
        payload = await self.body()
        return await asyncio.to_thread(
            self.app.maintenance.check_backup, payload.get("name"), int(time.time())
        )

    @endpoint
    async def pause(self):
        return self.app.pause.status()

    @endpoint
    async def resume(self):
        self.app.pause.end()
        return self.app.pause.status()

    @endpoint
    async def download(self, job_id: str):
        found = await asyncio.to_thread(
            self.app.maintenance.get_artifact, job_id, actor=self.actor
        )
        if found is None:
            raise ApiError("NOT_FOUND", "文件不存在、已过期或不属于当前用户。", 404)
        path, filename = found
        return FileReply(path, filename, "application/zip")
