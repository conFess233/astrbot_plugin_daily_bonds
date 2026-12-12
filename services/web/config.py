"""配置读取、可选模型与人格、AI 文案试生成、回复形式预览。保存配置由 plans 提交。"""

from __future__ import annotations

import asyncio
import base64
import time
from pathlib import Path
from typing import Any

from ..llm_replies import LLM_REPLY_KEYS, LLMReplyWriter
from ..llm_replies import SYSTEM_PROMPT as REPLY_SYSTEM_PROMPT
from ..message_templates import (
    IMAGE_TOKEN,
    MESSAGE_CONTEXT,
    render_message,
    set_message_values,
)
from ..settings import validate_config
from .base import ApiError, Resource, Route, endpoint

# 试生成使用的示例人物，与回复预览一致；不读取真实群成员。
_SAMPLE_VALUES = {
    "actor_name": "小明",
    "name": "示例角色",
    "subject_name": "示例角色",
    "owner_name": "小红",
    "sender_name": "小明",
    "recipient_name": "小红",
    "target_name": "示例群友",
    "role": "老婆",
}


class ConfigRoutes(Resource):
    def routes(self) -> list[Route]:
        return [
            ("config", self.read, "GET", "Read global or group configuration"),
            ("config/schema", self.schema, "GET", "Describe every setting"),
            ("config/presets", self.presets, "GET", "List group presets"),
            ("config/llm-options", self.llm_options, "GET", "List models and personas"),
            ("config/llm-preview", self.llm_preview, "POST", "Try an AI reply"),
            ("config/render-preview", self.render_preview, "POST", "Preview replies"),
        ]

    @endpoint
    async def read(self):
        scope_id = await self.query_scope()
        return await asyncio.to_thread(self.app.config.view, scope_id, int(time.time()))

    @endpoint
    async def schema(self):
        return self.app.config.schema()

    @endpoint
    async def presets(self):
        return await asyncio.to_thread(self.app.config.presets)

    @endpoint
    async def llm_options(self):
        llm = self.app.llm
        return {
            "available": llm is not None,
            "providers": llm.list_providers() if llm else [],
            "personas": llm.list_personas() if llm else [],
            # 内置的文案系统提示词，管理页用于占位与“填入内置提示词”。
            "reply_system_prompt": REPLY_SYSTEM_PROMPT,
        }

    @endpoint
    async def llm_preview(self):
        """用草稿配置与示例人物实际调用一次模型；结果只返回页面，不发送到群。"""

        if self.app.llm is None:
            raise ApiError("LLM_UNAVAILABLE", "插件尚未就绪，暂时无法试生成。", 503)
        payload = await self.body()
        key = payload.get("key")
        if key not in LLM_REPLY_KEYS:
            raise ApiError("INVALID_KEY", "这条回复不支持 AI 生成。")
        config, _ = await self._draft(payload)
        config["messages"]["results"][key]["llm"] = True
        config["messages"]["results"][key]["enabled"] = True
        validate_config(config)
        scope_id, umo = await asyncio.to_thread(
            self._preview_session, payload.get("scope_id")
        )
        if config["llm"]["provider_mode"] == "follow" and not umo:
            raise ApiError(
                "NO_SESSION",
                "“跟随会话”需要至少一个已使用过插件的群；请先选择群或改为指定模型。",
            )
        token = MESSAGE_CONTEXT.set(
            {"scope_id": scope_id, "umo": umo or "preview", **_SAMPLE_VALUES}
        )
        try:
            preset = render_message(config, "results", key, name=_SAMPLE_VALUES["name"])
            result = await LLMReplyWriter(self.app.llm).rewrite(preset)
        finally:
            MESSAGE_CONTEXT.reset(token)
        if not getattr(result, "generated", False):
            raise ApiError(
                "LLM_FAILED",
                "生成失败、超时或达到频率上限；群里会改发预设文案。请检查模型配置后重试。",
                502,
            )
        return {"text": str(result).replace(IMAGE_TOKEN, "").strip()}

    async def _draft(self, payload: dict[str, Any]) -> tuple[dict[str, Any], Any]:
        scope_id = await asyncio.to_thread(self.resolve_scope, payload.get("scope_id"))
        config = await asyncio.to_thread(
            self.app.config.draft,
            scope_id,
            payload.get("changes") or {},
            payload.get("resets") or [],
        )
        return config, scope_id

    def _preview_session(self, raw_scope: Any) -> tuple[int, str]:
        """试生成使用所选群的会话；全局配置下使用最近加入的群。"""

        scope_id = self.resolve_scope(raw_scope)
        with self.storage.read() as db:
            if scope_id is not None:
                row = db.execute(
                    "SELECT id,umo FROM scopes WHERE id=?", (scope_id,)
                ).fetchone()
            else:
                row = db.execute(
                    "SELECT id,umo FROM scopes ORDER BY id DESC LIMIT 1"
                ).fetchone()
        # 作用域编号用于每群频率计数；没有群时用 0 单独计数。
        return (int(row["id"]), str(row["umo"] or "")) if row else (0, "")

    @endpoint
    async def render_preview(self):
        """用草稿（没有改动时即已保存配置）渲染“姻缘帮助”，同时返回卡片和纯文本。"""

        runtime = self.app.runtime
        if runtime is None:
            raise ApiError("PREVIEW_UNAVAILABLE", "插件尚未完成初始化。", 503)
        config, _ = await self._draft(await self.body())
        result: dict[str, Any] = {}
        for mode in ("text", "card"):
            token = MESSAGE_CONTEXT.set({})
            try:
                set_message_values(render={"mode": mode, "types": {}})
                reply = await runtime.features.help({"config": config})
            finally:
                MESSAGE_CONTEXT.reset(token)
            if mode == "text":
                result["text"] = str(getattr(reply, "fallback_text", "") or reply)
                continue
            paths = getattr(reply, "image_paths", ())
            if not paths:
                result["image"] = None
                result["image_error"] = (
                    "卡片渲染不可用或失败，群内会改发纯文本。"
                    if runtime.cards.available
                    else "未连接 AstrBot 渲染服务。"
                )
                continue
            try:
                payload = await asyncio.to_thread(Path(paths[0]).read_bytes)
                result["image"] = (
                    "data:image/jpeg;base64," + base64.b64encode(payload).decode()
                )
            finally:
                for path in getattr(reply, "cleanup_paths", ()):
                    Path(path).unlink(missing_ok=True)
        return result
