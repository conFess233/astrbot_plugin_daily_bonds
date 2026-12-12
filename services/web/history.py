"""群内操作记录与 AI 好感度评估记录。"""

from __future__ import annotations

import asyncio
import time

from astrbot.api.web import request

from .base import Resource, Route, endpoint


class HistoryRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("history", self.list, "GET", "List operation history"),
            ("history/sentiment", self.sentiment, "GET", "List AI evaluations"),
        ]

    @endpoint
    async def list(self):
        since, until = (
            self.query_integer(name, 0, 0, 9_999_999_999)
            if request.query.get(name) not in (None, "")
            else None
            for name in ("since", "until")
        )
        if since is not None and until is not None and until < since:
            raise ValueError("结束时间不得早于开始时间。")
        return await asyncio.to_thread(
            self.app.queries.history,
            await self.required_scope(),
            since=since,
            until=until,
            user_id=self.query_text("user_id"),
            kind=self.query_text("kind", 32),
            outcome=self.query_text("outcome", 16),
            **self.page(),
        )

    @endpoint
    async def sentiment(self):
        return await asyncio.to_thread(
            self.app.queries.sentiment,
            await self.query_scope(),
            user_id=self.query_text("user_id"),
            status=self.query_text("status", 16),
            since=int(time.time()) - 7 * 86400,
            **self.page(),
        )
