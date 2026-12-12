"""业务结果到回复文本、图片卡片与消息链的转换。"""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from astrbot.api import logger

from .avatar_cache import AvatarCache
from .cards import CardRow, CardService, data_uri, render_mode
from .message_aliases import MESSAGE_ALIASES, SYSTEM_MESSAGES
from .message_templates import (
    IMAGE_TOKEN,
    MESSAGE_CONTEXT,
    MessageText,
    render_message,
    set_message_values,
)
from .storage import SQLiteStorage


@dataclass(frozen=True, slots=True)
class RuntimeReply:
    text: str
    image_paths: tuple[Path, ...] = ()
    cleanup_paths: tuple[Path, ...] = ()
    starts_cooldown: bool = True
    fallback_text: str = ""
    merge_forward: bool = False
    text_chunks: tuple[str, ...] = ()


class ReplyBuilder:
    """把业务结果格式化为文字或卡片回复，并提供回复共用的名称与头像查询。"""

    def __init__(
        self, storage: SQLiteStorage, cards: CardService, avatar_cache: AvatarCache
    ) -> None:
        self.storage = storage
        self.cards = cards
        self.avatar_cache = avatar_cache
        # 由运行时注入；为 None 时所有回复使用预设文案。
        self.llm_writer: Any = None

    async def rewrite(self, text: str) -> str:
        """开启了 LLM 文案的回复改用模型生成；未开启或失败时原样返回。"""

        if self.llm_writer is None or not getattr(text, "llm", None):
            return text
        return await self.llm_writer.rewrite(text)

    async def reply_with_card(
        self,
        text: str,
        title: str,
        rows: Sequence[CardRow],
        *,
        fallback_text: str = "",
        merge_long: bool = False,
        chunk_chars: int = 1500,
        **options: Any,
    ) -> RuntimeReply:
        if not text.strip():
            return RuntimeReply(text)
        fallback = (
            fallback_text
            or text.replace(IMAGE_TOKEN, "")
            or getattr(text, "fallback", "")
        )
        if options.get("ranking"):
            kind = "rank"
        elif rows and rows[0].pair_scores is not None:
            kind = "affection"
        else:
            kind = "list"
        images: tuple[Path, ...] = ()
        if IMAGE_TOKEN in text and render_mode(kind) == "card":
            try:
                images = await self.cards.render(title, rows, **options)
            except Exception:  # noqa: BLE001 - 渲染降级为文字
                logger.warning("今日姻缘：卡片渲染失败，降级为文字。", exc_info=True)
        visible = text.replace(IMAGE_TOKEN, "")
        if not images and not visible.strip():
            visible = fallback
        message = (
            text
            if images
            else MessageText(
                visible,
                quote_source=getattr(text, "quote_source", False),
                fallback=fallback,
            )
        )
        limit = CardService.page_capacity(
            max_rows=int(options.get("max_rows", 20)),
            ranking=bool(options.get("ranking")),
            pairs=bool(options.get("pairs")),
        )
        merged = merge_long and (len(rows) > limit or len(images) > 1)
        chunks: list[str] = []
        if merged and not images:
            current: list[str] = []
            for line in visible.splitlines():
                for offset in range(0, max(1, len(line)), chunk_chars):
                    part = line[offset : offset + chunk_chars]
                    if current and (
                        len(current) >= limit
                        or sum(map(len, current)) + len(current) + len(part)
                        > chunk_chars
                    ):
                        chunks.append("\n".join(current))
                        current = []
                    current.append(part)
            if current:
                chunks.append("\n".join(current))
        return RuntimeReply(
            message,
            images,
            images,
            fallback_text=fallback,
            merge_forward=merged,
            text_chunks=tuple(chunks),
        )

    async def result_reply(
        self,
        code: str,
        data: Mapping[str, Any],
        mode: str,
        config: Mapping[str, Any],
        *,
        accept_keyword: str = "接受赠送",
    ) -> str | RuntimeReply:
        relation_id = data.get("relationship_id")
        if data.get("invite_id"):
            scope_id = MESSAGE_CONTEXT.get().get("scope_id")
            invite = (
                await asyncio.to_thread(self.invite, scope_id, str(data["invite_id"]))
                if scope_id is not None
                else None
            )
            if invite:
                relation_id = relation_id or invite["relationship_id"]
                names = MESSAGE_CONTEXT.get().get("member_names", {})
                set_message_values(
                    sender_name=names.get(str(invite["sender_id"]), "群友"),
                    recipient_name=names.get(str(invite["recipient_id"]), "群友"),
                )
        if relation_id:
            relation = await asyncio.to_thread(
                self.relationship_display, str(relation_id)
            )
            if relation:
                set_message_values(
                    subject_name=relation["name"],
                    subject_id=str(relation["subject_id"]),
                    subject_kind=relation["subject_kind"],
                )
        if data.get("candidate"):
            set_message_values(subject_name=data["candidate"]["name"])
        text = await self.rewrite(
            self._format_result(code, data, mode, config, accept_keyword=accept_keyword)
        )
        if code == "CAPACITY_FULL":
            relationships = data.get("relationships", ())
            names = "、".join(str(item["name"]) for item in relationships)
            if mode in {"wife", "husband"} and config["modes"][mode]["capacity"] == 1:
                text = render_message(
                    config,
                    "results",
                    f"capacity_full_single_{mode}",
                    name=names,
                    names=names,
                )
            if IMAGE_TOKEN not in text or not relationships:
                return RuntimeReply(text, starts_cooldown=False)
            details = [
                await asyncio.to_thread(self.relationship_display, str(item["id"]))
                for item in relationships
            ]
            avatars = await self.avatars(
                [
                    item["subject_id"]
                    for item in details
                    if item and item["subject_kind"] == "member"
                ],
                config,
            )
            rows = [
                CardRow(
                    str(item["name"]),
                    image_path=self.snapshot_image_path(item["image_paths"]),
                    avatar_path=avatars.get(item["subject_id"]),
                )
                for item in details
                if item
            ]
            if len(rows) == 1:
                image = rows[0].image_path or rows[0].avatar_path
                return RuntimeReply(
                    text, (image,) if image else (), starts_cooldown=False
                )
            card = await self.reply_with_card(
                text, render_message(config, "titles", "existing"), rows
            )
            return RuntimeReply(
                card.text,
                card.image_paths,
                card.cleanup_paths,
                starts_cooldown=False,
                fallback_text=card.fallback_text,
            )
        if code in {"DRAWN", "DESIGNATED_DRAWN", "FORCED"} and IMAGE_TOKEN in text:
            item = await asyncio.to_thread(
                self.relationship_display, str(data["relationship_id"])
            )
            if item is not None:
                image = (
                    (await self.avatars([item["subject_id"]], config)).get(
                        item["subject_id"]
                    )
                    if item["subject_kind"] == "member"
                    else self.snapshot_image_path(item["image_paths"])
                )
                card = await self._draw_card(text, item, image, code, data)
                if card is not None:
                    return card
                return RuntimeReply(text, (image,) if image else ())
        successful = code in {
            "DRAWN",
            "DESIGNATED_DRAWN",
            "STEAL_FAILED",
            "STOLEN",
            "FORCED",
            "FORCE_FAILED",
            "DIVORCED",
            "GIFTED",
            "INVITE_CREATED",
            "GIFT_ACCEPTED",
            "INVITE_REJECTED",
            "INVITE_CANCELLED",
        }
        return RuntimeReply(text, starts_cooldown=successful)

    async def _draw_card(
        self,
        text: str,
        item: Mapping[str, Any],
        image: Path | None,
        code: str,
        data: Mapping[str, Any],
    ) -> RuntimeReply | None:
        """卡片模式下把抽取结果渲染为一张卡片；不可用或失败时返回 None。"""

        if not self.cards.available or render_mode("draw") != "card":
            return None
        member = item["subject_kind"] == "member"
        source = (
            "管理员设置"
            if data.get("admin_set")
            else "强娶"
            if code == "FORCED"
            else "指定"
            if code == "DESIGNATED_DRAWN"
            else "抽取"
        )
        facts = [{"text": source, "tone": ""}]
        facts.extend({"text": fact, "tone": "pink"} for fact in data.get("facts", ()))
        message = text.replace(IMAGE_TOKEN, "").strip()
        subject_name = str(item["name"])
        # 模型生成的文案整句放在卡片正文，标签行只显示来源。
        generated = bool(getattr(text, "generated", False))
        portrait = await asyncio.to_thread(data_uri, image, 720 if not member else 360)
        try:
            path = await self.cards.render_template(
                "draw.html",
                {
                    "kicker": source
                    if generated
                    else message.replace(subject_name, "").strip(" ：:，,") or source,
                    "subject_name": subject_name,
                    "message": message if generated else "",
                    "image": "" if member else portrait,
                    "avatar": portrait if member else "",
                    "initial": subject_name[:1] or "?",
                    "facts": facts,
                },
            )
        except Exception:  # noqa: BLE001 - 渲染降级为文字和原图
            logger.warning(
                "今日姻缘：抽取卡片渲染失败，发送文字和原图。", exc_info=True
            )
            return None
        return RuntimeReply(
            MessageText(
                IMAGE_TOKEN,
                quote_source=getattr(text, "quote_source", False),
                fallback=message,
            ),
            (path,),
            (path,),
            fallback_text=message,
        )

    def relationship_display(self, relationship_id: str) -> dict[str, Any] | None:
        with self.storage.read() as db:
            row = db.execute(
                """SELECT r.scope_id,r.subject_id,r.subject_kind,s.name,
                          (SELECT GROUP_CONCAT(mb.relative_path,'|') FROM snapshot_images si
                           JOIN media_blobs mb ON mb.hash=si.media_hash WHERE si.snapshot_id=s.id) AS image_paths
                   FROM relationships r JOIN subject_snapshots s ON s.id=r.snapshot_id WHERE r.id=?""",
                (relationship_id,),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        if result["subject_kind"] == "member":
            result["name"] = self.member_names(result["scope_id"]).get(
                str(result["subject_id"]), "群友"
            )
        return result

    async def avatars(
        self,
        user_ids: list[str],
        config: Mapping[str, Any],
        *,
        group_ids: list[str] | tuple[str, ...] = (),
    ) -> dict[str, Path | None]:
        if not user_ids and not group_ids:
            return {}
        resources = config["resources"]
        try:
            return await self.avatar_cache.get_many(
                user_ids,
                ttl_seconds=resources["avatar_cache_ttl_seconds"],
                max_entries=resources["avatar_cache_max_entries"],
                group_ids=group_ids,
            )
        except Exception:  # noqa: BLE001 - 头像降级为占位图
            logger.exception("今日姻缘：头像读取失败，使用占位图。")
            return {}

    def snapshot_image_path(self, image_paths: str | None) -> Path | None:
        if not image_paths:
            return None
        media_root = (self.storage.database_path.parent / "media").resolve()
        candidates = image_paths.split("|")
        random.shuffle(candidates)
        for relative in candidates:
            candidate = (media_root / relative).resolve()
            if media_root in candidate.parents and candidate.is_file():
                return candidate
        return None

    @staticmethod
    def _format_result(
        code: str,
        data: Mapping[str, Any],
        mode: str,
        config: Mapping[str, Any],
        *,
        accept_keyword: str = "接受赠送",
    ) -> str:
        if code in {"DRAWN", "DESIGNATED_DRAWN"}:
            return render_message(
                config,
                "results",
                "admin_set_wife"
                if data.get("admin_set")
                else "draw_member_mutual"
                if data.get("mutual")
                else f"designated_{mode}"
                if code == "DESIGNATED_DRAWN"
                else f"draw_{mode}",
                name=data["candidate"]["name"],
            )
        if code == "FORCED":
            return render_message(
                config,
                "results",
                "force_success",
                name=data["candidate"]["name"],
            )
        if code == "INVITE_CREATED":
            return render_message(
                config,
                "results",
                "invite_created",
                invite_id=data["invite_id"],
                accept_keyword=accept_keyword,
            )
        if code == "CAPACITY_FULL":
            names = "、".join(
                str(item["name"]) for item in data.get("relationships", ())
            )
            return render_message(
                config, "results", "capacity_full", names=names, name=names
            )
        key = code.lower()
        if code == "NO_CANDIDATE" and mode == "member":
            key = "no_candidate_member"
        if (
            key in config["messages"]["results"]
            or ("results", key) in MESSAGE_ALIASES
            or f"results.{key}" in SYSTEM_MESSAGES
        ):
            available_at = data.get("available_at")
            return render_message(
                config,
                "results",
                key,
                invite_id=data.get("invite_id"),
                limit=data.get("limit"),
                remaining_seconds=max(0, int(available_at) - int(time.time()))
                if available_at
                else 0,
            )
        return render_message(config, "results", "unknown_result", code=code)

    def member_names(self, scope_id: int) -> dict[str, str]:
        with self.storage.read() as db:
            rows = db.execute(
                "SELECT user_id,nickname,card FROM members WHERE scope_id=?",
                (scope_id,),
            ).fetchall()
        return {
            str(row["user_id"]): str(row["card"] or row["nickname"] or "群友")
            for row in rows
        }

    def invite(self, scope_id: int, invite_id: str):
        with self.storage.read() as db:
            row = db.execute(
                "SELECT * FROM gift_invites WHERE scope_id=? AND id=?",
                (scope_id, invite_id),
            ).fetchone()
        return row
