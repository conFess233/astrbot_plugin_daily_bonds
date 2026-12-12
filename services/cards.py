"""通过 AstrBot t2i 服务渲染卡片，并按配置选择卡片或纯文本。

t2i 服务读不到插件的本地文件，角色图与头像先缩成小图再以 data URI 写入模板数据。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import math
import os
import shutil
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from .message_templates import MESSAGE_CONTEXT

TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "resources" / "templates"
RenderHtml = Callable[..., Awaitable[str]]
# 截图使用 JPEG：PNG 不接受宿主默认附带的 quality 参数。
# t2i 服务默认视口高 720px，整页截图不会矮于视口；调低视口高度让图片贴合卡片内容。
_RENDER_OPTIONS = {
    "full_page": True,
    "type": "jpeg",
    "quality": 90,
    "viewport_height": 1,
}
# 多列卡片按模板加宽视口，一张图排更多列；默认 800px 下排行会截断消息数与活跃天数。
_VIEWPORT_WIDTHS = {"ranking.html": 1900, "list.html": 1600, "pairs.html": 1400}
_RANK_COLUMNS = 5
_RANK_ROWS_PER_COLUMN = 10
# 全群亲密度按对合并后只展示前 50 对，一张图放下。
PAIR_LIMIT = 50
_PAIR_TOP = 3
# 一次回复分成多张卡片时同时渲染的张数。
_RENDER_CONCURRENCY = 3
# 帮助等固定内容卡片的缓存张数（按群配置不同会有多张）。
_CARD_CACHE_LIMIT = 32


@dataclass(frozen=True, slots=True)
class CardRow:
    primary: str
    secondary: str = ""
    image_path: Path | None = None
    avatar_path: Path | None = None
    other_avatar_path: Path | None = None
    avatar_user_id: str = ""
    other_avatar_user_id: str = ""
    pair_names: tuple[str, str] | None = None
    pair_rank: int = 0
    pair_scores: tuple[int, int] | None = None
    pair_score_labels: tuple[str, str] | None = None
    source_label_parts: tuple[str, str, str] | None = None
    source_avatar_path: Path | None = None
    source_user_id: str = ""
    score: int | None = None
    badge: str = ""
    highlight: bool = False
    tone: str = ""


def render_mode(kind: str, render: Mapping[str, Any] | None = None) -> str:
    """返回某类回复的生效形式：`card` 或 `text`。"""

    render = render or MESSAGE_CONTEXT.get().get("render") or {}
    chosen = render.get("types", {}).get(kind, "inherit")
    if chosen in {"card", "text"}:
        return chosen
    return "text" if render.get("mode") == "text" else "card"


@lru_cache(maxsize=512)
def _data_uri_cached(path: str, mtime_ns: int, max_side: int) -> str:
    with Image.open(path) as opened:
        image = ImageOps.exif_transpose(opened)
        image.thumbnail((max_side, max_side))
        if image.mode not in {"RGB", "RGBA"}:
            image = image.convert("RGBA" if "A" in image.getbands() else "RGB")
        stream = io.BytesIO()
        image.save(stream, format="WEBP", quality=82, method=4)
    return "data:image/webp;base64," + base64.b64encode(stream.getvalue()).decode()


def data_uri(path: Path | None, max_side: int) -> str:
    """把本地图片缩小后编码为 data URI；读取失败返回空串，由模板显示占位。"""

    if path is None:
        return ""
    try:
        stat = path.stat()
        return _data_uri_cached(str(path), stat.st_mtime_ns, max_side)
    except (OSError, ValueError, Image.DecompressionBombError):
        return ""


def _initial(name: str) -> str:
    stripped = (name or "").strip()
    return stripped[:1] or "?"


@lru_cache(maxsize=16)
def _template(name: str) -> str:
    theme = (TEMPLATE_DIR / "theme.css").read_text(encoding="utf-8")
    source = (TEMPLATE_DIR / name).read_text(encoding="utf-8")
    return source.replace("/*THEME*/", theme)


def _cached_card(cache_dir: Path, digest: str) -> Path | None:
    for path in cache_dir.glob(f"{digest}.*"):
        if path.is_file():
            try:
                os.utime(path)  # 按最近使用时间淘汰
            except OSError:
                pass
            return path
    return None


def _store_card(rendered: Path, cache_dir: Path, digest: str) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    target = cache_dir / f"{digest}{rendered.suffix or '.jpg'}"
    temporary = target.with_name(f".{target.name}.tmp")
    shutil.copyfile(rendered, temporary)
    os.replace(temporary, target)
    rendered.unlink(missing_ok=True)
    cards = sorted(
        (path for path in cache_dir.iterdir() if path.is_file() and path != target),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    for stale in cards[_CARD_CACHE_LIMIT - 1 :]:
        stale.unlink(missing_ok=True)
    return target


class CardService:
    """把卡片数据交给宿主 html_render；未提供渲染器时总是返回空结果。"""

    def __init__(self, render_html: RenderHtml | None) -> None:
        self.render_html = render_html
        # 最近一次渲染失败的（时间, 原因），供运行检查使用。
        self.last_failure: tuple[int, str] | None = None

    @property
    def available(self) -> bool:
        return self.render_html is not None

    @staticmethod
    def page_capacity(
        *, max_rows: int, ranking: bool = False, pairs: bool = False, **_: Any
    ) -> int:
        if max_rows < 1:
            raise ValueError("每张卡片的行数必须为正数。")
        if pairs:
            return PAIR_LIMIT
        if ranking:
            return min(max_rows, _RANK_COLUMNS * _RANK_ROWS_PER_COLUMN)
        return max_rows

    async def render_template(self, name: str, data: Mapping[str, Any]) -> Path:
        """渲染单张卡片并返回宿主下载的图片路径；失败抛出异常由调用方降级。"""

        if self.render_html is None:
            raise RuntimeError("卡片渲染不可用")
        options = dict(_RENDER_OPTIONS)
        if name in _VIEWPORT_WIDTHS:
            options["viewport_width"] = _VIEWPORT_WIDTHS[name]
        try:
            path = await self.render_html(
                _template(name), dict(data), return_url=False, options=options
            )
            result = Path(str(path))
            if not result.is_file():
                raise OSError("t2i 服务未返回图片文件")
        except Exception as exc:
            self.last_failure = (int(time.time()), type(exc).__name__)
            raise
        return result

    async def render(
        self,
        title: str,
        rows: Sequence[CardRow],
        *,
        header_avatar_path: Path | None = None,
        header_name: str = "",
        max_rows: int = 20,
        empty_text: str = "暂无记录。",
        ranking: bool = False,
        pairs: bool = False,
        subtitle: str = "",
        range_label: str = "",
        **_: Any,
    ) -> tuple[Path, ...]:
        """按行数分成多张卡片；任一张失败时清理已生成的图片并抛出异常。"""

        if self.render_html is None:
            return ()
        if pairs:
            header = await asyncio.to_thread(data_uri, header_avatar_path, 160)
            data = await asyncio.to_thread(self._pair_rows, rows[:PAIR_LIMIT])
            data.update(
                title=title,
                subtitle=subtitle,
                range_label=range_label,
                header_avatar=header,
                empty_text=empty_text,
            )
            return (await self.render_template("pairs.html", data),)
        per_card = self.page_capacity(max_rows=max_rows, ranking=ranking)
        chunks = [rows[i : i + per_card] for i in range(0, len(rows), per_card)] or [()]
        header = await asyncio.to_thread(data_uri, header_avatar_path, 160)
        jobs: list[tuple[str, dict[str, Any]]] = []
        for index, chunk in enumerate(chunks, start=1):
            page_label = f"分图 {index}/{len(chunks)}" if len(chunks) > 1 else ""
            if rows and rows[0].pair_scores is not None:
                jobs.append(("affection.html", await self._affection(title, chunk)))
            elif ranking:
                jobs.append(
                    (
                        "ranking.html",
                        {
                            "title": title,
                            "subtitle": " · ".join(
                                filter(None, (subtitle, page_label))
                            ),
                            "range_label": range_label,
                            "header_avatar": header,
                            "empty_text": empty_text,
                            "rows": await asyncio.to_thread(self._rank_rows, chunk),
                            "columns": _RANK_COLUMNS,
                            "rows_per_column": max(
                                1,
                                min(
                                    _RANK_ROWS_PER_COLUMN,
                                    math.ceil(len(chunk) / _RANK_COLUMNS),
                                ),
                            ),
                        },
                    )
                )
            else:
                jobs.append(
                    (
                        "list.html",
                        {
                            "title": title,
                            "subtitle": subtitle,
                            "page_label": page_label,
                            "header": {"avatar": header, "name": header_name},
                            "empty_text": empty_text,
                            "rows": await asyncio.to_thread(self._list_rows, chunk),
                        },
                    )
                )
        # 多张卡片同时请求 t2i，限制并发以免压垮渲染服务。
        limit = asyncio.Semaphore(_RENDER_CONCURRENCY)

        async def render_one(name: str, data: dict[str, Any]) -> Path:
            async with limit:
                return await self.render_template(name, data)

        results = await asyncio.gather(
            *(render_one(name, data) for name, data in jobs), return_exceptions=True
        )
        paths = [result for result in results if isinstance(result, Path)]
        failure = next(
            (result for result in results if isinstance(result, BaseException)), None
        )
        if failure is not None:
            for path in paths:
                path.unlink(missing_ok=True)
            raise failure
        return tuple(paths)

    async def render_cached(
        self, name: str, data: Mapping[str, Any], cache_dir: Path
    ) -> Path:
        """渲染内容只由配置决定的卡片（如帮助），相同内容复用上次的图片。

        返回的文件属于缓存，调用方发送后不得删除。
        """

        payload = json.dumps(
            [_template(name), data], ensure_ascii=False, sort_keys=True, default=str
        )
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:32]
        cached = await asyncio.to_thread(_cached_card, cache_dir, digest)
        if cached is not None:
            return cached
        rendered = await self.render_template(name, data)
        return await asyncio.to_thread(_store_card, rendered, cache_dir, digest)

    @staticmethod
    def _list_rows(rows: Sequence[CardRow]) -> list[dict[str, Any]]:
        result = []
        for row in rows:
            owner, _, subject = row.primary.partition(" → ")
            source = None
            if row.source_label_parts is not None:
                before, name, after = row.source_label_parts
                source = {
                    "before": before,
                    "name": name,
                    "after": after,
                    "avatar": data_uri(row.source_avatar_path, 48),
                    "tone": "pink" if "抢" in before + after else "",
                }
            result.append(
                {
                    "primary": row.primary,
                    # 文字回复用方括号包住来源标签，卡片里已有标签样式。
                    "secondary": row.secondary.strip()
                    .removeprefix("[")
                    .removesuffix("]"),
                    "tone": row.tone,
                    "badge": row.badge,
                    "source": source,
                    "image": data_uri(row.image_path, 240),
                    "avatar": data_uri(row.avatar_path, 96),
                    "initial": _initial(owner),
                    "other_avatar": data_uri(row.other_avatar_path, 96),
                    "other_initial": _initial(subject)
                    if row.other_avatar_user_id
                    else "",
                }
            )
        return result

    @staticmethod
    def _rank_rows(rows: Sequence[CardRow]) -> list[dict[str, Any]]:
        return [
            {
                "rank": row.pair_rank,
                "name": row.primary,
                "detail": row.secondary,
                "badge": row.badge,
                "score": row.score,
                "highlight": row.highlight,
                "pair": list(row.pair_names) if row.pair_names else None,
                "avatar": data_uri(row.avatar_path, 96),
                "initial": _initial(row.primary),
            }
            for row in rows
        ]

    @staticmethod
    def _pair_rows(rows: Sequence[CardRow]) -> dict[str, Any]:
        """双向合并的亲密度对：前三名放大，其余两列按列排布。"""

        pairs = []
        for row in rows:
            left_name, right_name = row.pair_names or ("", "")
            forward, reverse = row.pair_scores or (0, 0)
            total = forward + reverse
            pairs.append(
                {
                    "rank": row.pair_rank,
                    "highlight": row.highlight,
                    "total": total,
                    "forward": forward,
                    "reverse": reverse,
                    # 12 段比例条中左 → 右所占段数。
                    "split": round(12 * forward / total) if total else 6,
                    "left": {
                        "name": left_name,
                        "avatar": data_uri(row.avatar_path, 128),
                        "initial": _initial(left_name),
                    },
                    "right": {
                        "name": right_name,
                        "avatar": data_uri(row.other_avatar_path, 128),
                        "initial": _initial(right_name),
                    },
                }
            )
        rest = pairs[_PAIR_TOP:]
        return {
            "top": pairs[:_PAIR_TOP],
            "rest": rest,
            "rows_per_column": max(1, math.ceil(len(rest) / 3)),
        }

    @staticmethod
    async def _affection(title: str, rows: Sequence[CardRow]) -> dict[str, Any]:
        row = rows[0]
        left_name, right_name = row.pair_names or ("", "")
        left, right = await asyncio.gather(
            asyncio.to_thread(data_uri, row.avatar_path, 192),
            asyncio.to_thread(data_uri, row.other_avatar_path, 192),
        )
        labels = row.pair_score_labels or ("", "")
        scores = row.pair_scores or (0, 0)
        return {
            "title": title,
            "left": {"name": left_name, "avatar": left, "initial": _initial(left_name)},
            "right": {
                "name": right_name,
                "avatar": right,
                "initial": _initial(right_name),
            },
            "scores": [
                {"score": scores[0], "label": labels[0]},
                {"score": scores[1], "label": labels[1]},
            ],
        }
