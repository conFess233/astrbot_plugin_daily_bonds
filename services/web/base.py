"""各资源共用的请求处理：登录检查、参数读取、上传暂存与统一的响应格式。"""

from __future__ import annotations

import asyncio
import functools
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from astrbot.api import logger
from astrbot.api.web import error_response, file_response, json_response, request

from ...models.errors import ConfigurationError, StorageError

if TYPE_CHECKING:
    from ..web_api import WebManager

Route = tuple[str, Callable[..., Awaitable[Any]], str, str]


class ApiError(Exception):
    """需要指定错误码或状态码时使用；其余异常由 ``endpoint`` 按类型转换。"""

    def __init__(self, code: str, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.status = status


@dataclass(frozen=True, slots=True)
class FileReply:
    path: Path
    filename: str
    content_type: str


def endpoint(handler: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """把返回数据的处理函数包装成接口：检查登录、统一响应、转换异常。"""

    @functools.wraps(handler)
    async def wrapped(self: Any, **path_params: str) -> Any:
        if not request.username:
            return _failure("UNAUTHENTICATED", "请先登录 AstrBot Dashboard。", 401)
        try:
            data = await handler(self, **path_params)
        except ApiError as exc:
            return _failure(exc.code, str(exc), exc.status)
        except (ValueError, TypeError, ConfigurationError) as exc:
            return _failure("INVALID_REQUEST", str(exc), 400)
        except StorageError as exc:
            return _failure("CONFLICT", str(exc), 409)
        except Exception:  # noqa: BLE001 - API 边界：记录堆栈并返回错误
            logger.exception("今日姻缘：管理接口 %s 处理失败。", handler.__name__)
            return _failure(
                "INTERNAL_ERROR", "操作失败，请刷新后重试；详情见 AstrBot 日志。", 500
            )
        if isinstance(data, FileReply):
            return file_response(
                data.path, filename=data.filename, content_type=data.content_type
            )
        return json_response({"ok": True, "data": data, "request_id": _request_id()})

    return wrapped


def _request_id() -> str:
    return str(uuid.uuid4())


def _failure(code: str, message: str, status: int) -> Any:
    return error_response(
        message,
        status_code=status,
        data={"code": code, "request_id": _request_id()},
    )


class Resource:
    """一组同类接口。``app`` 持有各业务服务与插件运行时。"""

    def __init__(self, app: WebManager) -> None:
        self.app = app
        self.storage = app.storage

    def routes(self) -> list[Route]:
        raise NotImplementedError

    @property
    def actor(self) -> str:
        return str(request.username)

    @staticmethod
    async def body() -> dict[str, Any]:
        payload = await request.json(default={})
        if not isinstance(payload, dict):
            raise TypeError("请求内容必须是 JSON 对象。")
        return payload

    @staticmethod
    def query_integer(name: str, default: int, minimum: int, maximum: int) -> int:
        raw = request.query.get(name)
        if raw in (None, ""):
            return default
        if not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal():
            raise ValueError(f"{name} 必须是十进制整数。")
        value = int(raw)
        if not minimum <= value <= maximum:
            raise ValueError(f"{name} 超出允许范围。")
        return value

    def page(self) -> dict[str, int]:
        return {
            "limit": self.query_integer("limit", 50, 1, 100),
            "offset": self.query_integer("offset", 0, 0, 1_000_000),
        }

    @staticmethod
    def query_text(name: str, maximum: int = 128) -> str | None:
        raw = request.query.get(name)
        if raw in (None, ""):
            return None
        if not isinstance(raw, str) or len(raw) > maximum or "\x00" in raw:
            raise ValueError(f"{name} 格式无效。")
        return raw

    async def query_scope(self) -> int | None:
        return await asyncio.to_thread(
            self.resolve_scope, request.query.get("scope_id")
        )

    async def required_scope(self) -> int:
        scope_id = await self.query_scope()
        if scope_id is None:
            raise ValueError("请先选择一个群。")
        return scope_id

    def resolve_scope(self, raw: Any) -> int | None:
        """把管理页传来的群编号转为整数；空值与 global 表示全局。"""

        if raw in (None, "", "global"):
            return None
        if isinstance(raw, str) and raw.isascii() and raw.isdecimal():
            raw = int(raw)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise TypeError("scope_id 必须是整数或 global。")
        with self.storage.read() as db:
            exists = db.execute("SELECT 1 FROM scopes WHERE id=?", (raw,)).fetchone()
        if exists is None:
            raise ValueError("scope_id 不属于当前插件实例。")
        return raw


@asynccontextmanager
async def saved_upload(
    directory: Path, missing: str
) -> AsyncIterator[tuple[Path, str]]:
    """把上传文件存到临时文件，用完即删；返回（路径, 原文件名）。"""

    files = await request.files()
    upload = files.get("file")
    if upload is None or not callable(getattr(upload, "save", None)):
        raise ApiError("MISSING_FILE", missing)

    def create() -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            prefix="upload-", suffix=".tmp", dir=directory, delete=False
        ) as stream:
            return Path(stream.name)

    temporary = await asyncio.to_thread(create)
    try:
        await upload.save(str(temporary))
        yield temporary, str(getattr(upload, "filename", None) or "")
    finally:
        await asyncio.to_thread(temporary.unlink, missing_ok=True)
