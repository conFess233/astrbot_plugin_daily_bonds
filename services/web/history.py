"""群内操作记录与 AI 好感度评估记录。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from typing import Any

from astrbot.api.web import request

from .base import Resource, Route, endpoint


class HistoryRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("history", self.list, "GET", "List operation history"),
            ("history/sentiment", self.sentiment, "GET", "Recent AI evaluations"),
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
            raise ValueError("until 不得早于 since。")
        return await asyncio.to_thread(
            self.app.queries.history,
            await self.required_scope(),
            since=since,
            until=until,
            **self.page(),
        )

    @endpoint
    async def sentiment(self):
        scope_id = await self.query_scope()
        return await asyncio.to_thread(self._sentiment_rows, scope_id)

    def _sentiment_rows(self, scope_id: int | None) -> list[dict[str, Any]]:
        """最近 30 个评估批次：时间、结果、对数、加减合计与每对的变化（用成员名称显示）。"""

        with self.storage.read() as db:
            rows = db.execute(
                """SELECT o.created_at,o.scope_id,o.result_code,o.data_json,s.group_id
                   FROM operation_log o
                   JOIN scopes s ON s.id=o.scope_id
                   WHERE o.kind='sentiment_adjust' AND (? IS NULL OR o.scope_id=?)
                   ORDER BY o.created_at DESC LIMIT 30""",
                (scope_id, scope_id),
            ).fetchall()
            names: dict[tuple[int, str], str] = {}
            for row in db.execute(
                """SELECT scope_id,user_id,card,nickname FROM members
                   WHERE scope_id IN (SELECT DISTINCT scope_id FROM operation_log
                                      WHERE kind='sentiment_adjust')"""
            ).fetchall():
                names[(int(row["scope_id"]), str(row["user_id"]))] = str(
                    row["card"] or row["nickname"] or row["user_id"]
                )
        result = []
        for row in rows:
            data: Mapping[str, Any] = json.loads(row["data_json"])
            items = data.get("adjustments", [])
            scope = int(row["scope_id"])
            result.append(
                {
                    "created_at": int(row["created_at"]),
                    "status": _BATCH_STATUS.get(
                        str(row["result_code"]), str(row["result_code"])
                    ),
                    "summary": _batch_summary(data),
                    "pairs": len(items),
                    "gained": sum(max(int(item["delta"]), 0) for item in items),
                    "lost": sum(max(-int(item["delta"]), 0) for item in items),
                    "details": "；".join(
                        f"{names.get((scope, item['source_id']), item['source_id'])}"
                        f"→{names.get((scope, item['target_id']), item['target_id'])}"
                        f" {int(item['delta']):+d}"
                        for item in items
                    ),
                }
            )
        return result


_BATCH_STATUS = {
    "APPLIED": "已计分",
    "EMPTY": "没有可计分的对话",
    "VOID": "作废：模型超时、限流或输出无法解析",
}


def _batch_summary(data: Mapping[str, Any]) -> str:
    """批次概况；旧记录没有这些字段时返回空。"""

    if "messages" not in data:
        return ""
    parts = [f"{int(data['messages'])} 条消息"]
    if "segments" in data:
        parts.append(
            f"模型给出 {int(data['segments']) + int(data.get('dropped', 0))} 段"
            f"（丢弃 {int(data.get('dropped', 0))} 段不合规）"
        )
        parts.append(f"计分 {int(data.get('scored', 0))} 对")
    return "，".join(parts)
