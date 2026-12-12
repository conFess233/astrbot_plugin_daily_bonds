"""写操作接口：生成计划、上传文件生成计划、提交计划。"""

from __future__ import annotations

import asyncio
import time

from .base import Resource, Route, endpoint, saved_upload


class PlanRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("plans", self.create, "POST", "Prepare a management change"),
            (
                "plans/upload/<kind>",
                self.create_from_upload,
                "POST",
                "Prepare a management change from an uploaded file",
            ),
            (
                "plans/<plan_id>/commit",
                self.commit,
                "POST",
                "Commit a prepared management change",
            ),
        ]

    @endpoint
    async def create(self):
        payload = await self.body()
        kind, params = payload.get("kind"), payload.get("params", {})
        if not isinstance(kind, str) or not isinstance(params, dict):
            raise TypeError("需要操作类型 kind 与参数对象 params。")
        if "scope_id" in params:
            scope_id = await asyncio.to_thread(self.resolve_scope, params["scope_id"])
            params = {**params, "scope_id": scope_id}
        return await self.app.plans.create(
            kind, params, actor=self.actor, now=int(time.time())
        )

    @endpoint
    async def create_from_upload(self, kind: str):
        incoming = self.storage.database_path.parent / "staging" / "incoming"
        async with saved_upload(incoming, "请选择文件。") as (path, _filename):
            return await self.app.plans.create(
                kind, {}, actor=self.actor, now=int(time.time()), upload=path
            )

    @endpoint
    async def commit(self, plan_id: str):
        payload = await self.body()
        return await self.app.plans.commit(
            plan_id,
            payload.get("choices"),
            actor=self.actor,
            now=int(time.time()),
        )
