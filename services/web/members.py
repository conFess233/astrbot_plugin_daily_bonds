"""群与群成员的查询：群列表、成员查找与详情、关系、亲密度、活跃度与赠送邀请。"""

from __future__ import annotations

import asyncio
import time

from astrbot.api.web import request

from .base import Resource, Route, endpoint


class ScopeRoutes(Resource):
    def routes(self) -> list[Route]:
        return [("scopes", self.list, "GET", "Search known groups")]

    @endpoint
    async def list(self):
        return await asyncio.to_thread(
            self.app.queries.scopes,
            query=self.query_text("q") or "",
            scope_id=await self.query_scope(),
            **self.page(),
        )


class MemberRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("members", self.list, "GET", "Search group members"),
            ("members/detail", self.detail, "GET", "Read a member's current state"),
            ("members/activity-day", self.activity_day, "GET", "Activity of one day"),
            ("members/relationships", self.relationships, "GET", "List relationships"),
            ("members/intimacy", self.intimacy, "GET", "List directed intimacy scores"),
            ("members/activity", self.activity, "GET", "List activity in a window"),
            ("members/invites", self.invites, "GET", "List gift invitations"),
        ]

    def _user(self) -> str:
        user_id = (self.query_text("user_id") or "").strip()
        if not user_id.isdecimal():
            raise ValueError("请填写 QQ 号。")
        return user_id

    @endpoint
    async def list(self):
        return await asyncio.to_thread(
            self.app.queries.members,
            await self.required_scope(),
            query=self.query_text("q") or "",
            **self.page(),
        )

    @endpoint
    async def detail(self):
        return await asyncio.to_thread(
            self.app.members.detail,
            await self.required_scope(),
            self._user(),
            int(time.time()),
        )

    @endpoint
    async def activity_day(self):
        return await asyncio.to_thread(
            self.app.members.activity_day,
            await self.required_scope(),
            self._user(),
            self.query_text("date", 10) or "",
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
            user_id=self.query_text("user_id"),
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
