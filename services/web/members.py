"""群与群成员的查询：群列表、今日状态、配额、关系、亲密度、活跃度与赠送邀请。"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from astrbot.api.web import request

from ..game_status import StatusService
from .base import Resource, Route, endpoint


class ScopeRoutes(Resource):
    def routes(self) -> list[Route]:
        return [("scopes", self.list, "GET", "List known bot and group scopes")]

    @endpoint
    async def list(self):
        return await asyncio.to_thread(self._list)

    def _list(self) -> Any:
        with self.storage.read() as db:
            rows = db.execute(
                "SELECT id,platform_id,self_id,group_id,created_at FROM scopes WHERE merged_into IS NULL ORDER BY platform_id,self_id,group_id LIMIT 500"
            ).fetchall()
        return [dict(row) for row in rows]


class MemberRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("members/status", self.status, "GET", "Read a member's daily status"),
            ("members/quota", self.quota, "GET", "Read a member's daily quota"),
            ("members/relationships", self.relationships, "GET", "List relationships"),
            ("members/intimacy", self.intimacy, "GET", "List directed intimacy scores"),
            ("members/activity", self.activity, "GET", "List activity in a window"),
            ("members/invites", self.invites, "GET", "List gift invitations"),
        ]

    @endpoint
    async def status(self):
        scope_id = await self.required_scope()
        user_id = (self.query_text("user_id") or "").strip()
        if not user_id.isdecimal():
            raise ValueError("请填写 QQ 号。")
        return await asyncio.to_thread(self._status, scope_id, user_id)

    def _status(self, scope_id: int, user_id: str) -> dict[str, Any]:
        with self.storage.read() as db:
            period = db.execute(
                "SELECT * FROM periods WHERE scope_id=? AND state='current'",
                (scope_id,),
            ).fetchone()
            members = {
                str(row["user_id"]): str(row["card"] or row["nickname"] or "群友")
                for row in db.execute(
                    "SELECT user_id,nickname,card FROM members WHERE scope_id=?",
                    (scope_id,),
                )
            }
        if period is None:
            raise ValueError("该群还没有当前周期，等群内有新消息后再查询。")
        config, _revision = self.storage.get_settings(scope_id)
        status = StatusService(self.storage).collect(
            scope_id=scope_id,
            period=dict(period),
            user_id=user_id,
            config=config,
            member_names=members,
            now=int(time.time()),
        )
        return {"name": members.get(user_id, "群友"), **status}

    @endpoint
    async def quota(self):
        scope_id = await self.required_scope()
        user_id = self.query_text("user_id")
        if user_id is None:
            raise ValueError("请填写用户 ID。")
        return await asyncio.to_thread(
            self.app.queries.quota,
            scope_id,
            self.query_text("mode", 16) or "wife",
            user_id,
            period_id=self.query_text("period_id"),
        )

    @endpoint
    async def relationships(self):
        return await asyncio.to_thread(
            self.app.queries.relationships,
            await self.required_scope(),
            period_id=self.query_text("period_id"),
            mode=self.query_text("mode", 16),
            query=str(request.query.get("q") or ""),
            **self.page(),
        )

    @endpoint
    async def intimacy(self):
        return await asyncio.to_thread(
            self.app.queries.intimacy,
            await self.required_scope(),
            source_id=self.query_text("source_id"),
            **self.page(),
        )

    @endpoint
    async def activity(self):
        return await asyncio.to_thread(
            self.app.queries.activity,
            await self.required_scope(),
            user_id=self.query_text("user_id"),
            window_days=self.query_integer("window_days", 7, 1, 365),
            now=int(time.time()),
            **self.page(),
        )

    @endpoint
    async def invites(self):
        return await asyncio.to_thread(
            self.app.queries.invites,
            await self.required_scope(),
            state=self.query_text("state", 16),
            **self.page(),
        )
