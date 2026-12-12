"""运行检查：逐项说明是否正常、影响什么、怎么处理。只读，结果不含群号、QQ 号与聊天内容。"""

from __future__ import annotations

import platform
import re
import shutil
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .catalog.core import aiohttp
from .storage import SQLiteStorage

if TYPE_CHECKING:
    from .web_api import WebManager

_STALE_BACKUP_DAYS = 30
_RECENT_FAILURES = 7 * 86400
_METADATA = Path(__file__).resolve().parents[1] / "metadata.yaml"


def plugin_version() -> str:
    found = re.search(r"^version:\s*(\S+)", _METADATA.read_text("utf-8"), re.MULTILINE)
    return found.group(1) if found else "未知"


def host_version() -> str:
    try:
        from astrbot.core.config.default import VERSION
    except ImportError:
        return "未知"
    return str(VERSION)


class DiagnosticsService:
    def __init__(self, app: WebManager) -> None:
        self.app = app
        self.storage: SQLiteStorage = app.storage
        self.data_root = app.storage.database_path.parent

    def report(self, now: int) -> dict[str, Any]:
        """``checks`` 每项含 name、state（ok/warn/bad）、text，需要处理时附 target。"""

        checks = []
        for name, check in _CHECKS:
            try:
                state, text, *target = check(self, now)
            except (OSError, sqlite3.Error) as exc:
                state, text, target = "bad", f"检查失败：{exc}", []
            checks.append(
                {
                    "name": name,
                    "state": state,
                    "text": text,
                    "target": target[0] if target else None,
                }
            )
        return {
            "checked_at": now,
            "versions": {
                "插件": plugin_version(),
                "AstrBot": host_version(),
                "Python": platform.python_version(),
                "SQLite": sqlite3.sqlite_version,
                "数据库": f"v{self.storage.schema_version}",
                "系统": platform.system(),
            },
            "checks": checks,
        }

    def _database_bytes(self) -> int:
        """数据库大小；未写回主文件的改动在 -wal 里，一并计算。"""

        path = self.storage.database_path
        wal = path.with_name(f"{path.name}-wal")
        return path.stat().st_size + (wal.stat().st_size if wal.is_file() else 0)

    def _database(self, _now: int) -> tuple[Any, ...]:
        with self.storage.read() as db:
            problems = db.execute("PRAGMA quick_check").fetchall()
        if len(problems) != 1 or problems[0][0] != "ok":
            return "bad", "数据库损坏，请用最近的备份恢复。", {"module": "system"}
        size = self._database_bytes()
        return "ok", f"完整，{size / 1048576:.1f} MB"

    def _disk(self, _now: int) -> tuple[Any, ...]:
        free = shutil.disk_usage(self.data_root).free
        with self.storage.read() as db:
            media = int(
                db.execute(
                    "SELECT COALESCE(SUM(byte_size),0) FROM media_blobs"
                ).fetchone()[0]
            )
        # 恢复备份时，暂存、自动备份与新旧数据会同时存在。
        needed = 3 * (media + self._database_bytes())
        text = f"剩余 {free / 1073741824:.1f} GB"
        if free < needed:
            return (
                "warn",
                f"{text}，不够完成一次备份恢复（约需 {needed / 1073741824:.1f} GB）。",
            )
        return "ok", text

    def _backup(self, now: int) -> tuple[Any, ...]:
        target = {"module": "system"}
        items = [item for item in self.app.maintenance.store.list() if item["complete"]]
        if not items:
            return "warn", "还没有完整备份。", target
        latest = items[0]
        if latest["check"] and not latest["check"]["ok"]:
            return "bad", f"最近的备份不能恢复：{latest['check']['problem']}", target
        # 恢复前的自动备份不会立即校验，以最近一份校验过的为准。
        verified = [item for item in items if item["check"] and item["check"]["ok"]]
        if not verified:
            return "warn", "现有的完整备份都还没有校验能否恢复。", target
        days = (now - verified[0]["created_at"]) // 86400
        age = f"可以恢复的最近一份在 {days} 天前" if days else "一天内有可以恢复的备份"
        if days >= _STALE_BACKUP_DAYS:
            return "warn", f"{age}，建议重新备份。", target
        return "ok", age

    def _images(self, _now: int) -> tuple[Any, ...]:
        with self.storage.read() as db:
            paths = [
                str(row[0])
                for row in db.execute("SELECT relative_path FROM media_blobs")
            ]
            missing = int(
                db.execute(
                    """SELECT COUNT(*) FROM characters c WHERE c.deleted_at IS NULL AND c.enabled=1
                       AND NOT EXISTS(SELECT 1 FROM character_images ci WHERE ci.character_id=c.id)"""
                ).fetchone()[0]
            )
        media = self.data_root / "media"
        lost = sum(not (media / path).is_file() for path in paths)
        target = {"module": "catalog", "params": {"status": "missing_images"}}
        if lost:
            return (
                "bad",
                f"{lost} 张图片的文件丢失，会导致备份失败。内置角色可在角色页补下，自己上传的请重新上传。",
                {"module": "catalog", "params": {"status": "", "refill": True}},
            )
        if missing:
            return "warn", f"{missing} 个启用的角色没有图片，群里不会抽到它们。", target
        return "ok", f"{len(paths)} 张图片齐全"

    def _members(self, now: int) -> tuple[Any, ...]:
        runtime = self.app.runtime
        if runtime is None:
            return "warn", "插件尚未就绪。"
        recent = [
            reason
            for failed_at, reason in runtime.adapter.member_failures.values()
            if now - failed_at < 86400
        ]
        if not recent:
            return "ok", "最近一天没有读取失败"
        return (
            "bad",
            f"{len(recent)} 个群读取不到最新的群成员（{recent[-1]}）。没有名单时，除帮助外的指令都不可用；请检查 OneBot 连接。",
        )

    def _cards(self, now: int) -> tuple[Any, ...]:
        runtime = self.app.runtime
        if runtime is None or not runtime.cards.available:
            return "warn", "宿主没有提供图片渲染，回复使用纯文本。"
        failure = runtime.cards.last_failure
        if failure and now - failure[0] < 86400:
            return (
                "warn",
                f"最近一天有卡片渲染失败（{failure[1]}），已改发文字；请检查 AstrBot 的文转图服务。",
                {"module": "rules", "params": {"path": "render.mode"}},
            )
        return "ok", "最近一天没有渲染失败"

    def _models(self, _now: int) -> tuple[Any, ...]:
        with self.storage.read() as db:
            scope_ids = [int(row[0]) for row in db.execute("SELECT id FROM scopes")]
        configs = [self.storage.get_settings(item)[0] for item in (None, *scope_ids)]
        used = any(
            config["sentiment"]["enabled"]
            or any(
                isinstance(entry, dict) and entry.get("llm")
                for entries in config["messages"].values()
                for entry in entries.values()
            )
            for config in configs
        )
        if not used:
            return "ok", "没有开启 AI 文案或好感度评估"
        llm: Any = self.app.llm
        if llm is None or not llm.list_providers():
            return (
                "bad",
                "已开启 AI 功能，但 AstrBot 没有可用的对话模型；文案改用预设，评估不会进行。",
                {"module": "rules", "params": {"path": "llm.provider_mode"}},
            )
        return "ok", "可用"

    def _notifications(self, now: int) -> tuple[Any, ...]:
        with self.storage.read() as db:
            failed = int(
                db.execute(
                    "SELECT COUNT(*) FROM notification_outbox WHERE state='failed' AND created_at>?",
                    (now - _RECENT_FAILURES,),
                ).fetchone()[0]
            )
        if failed:
            return (
                "warn",
                f"最近 7 天有 {failed} 条群通知没有发出，通常是机器人被禁言或掉线。",
            )
        return "ok", "最近 7 天没有发送失败"

    def _dependencies(self, _now: int) -> tuple[Any, ...]:
        if aiohttp is None:
            return (
                "bad",
                "缺少 aiohttp，不能下载角色图片；请重新安装插件依赖（requirements.txt）。",
            )
        return "ok", "已安装"


_CHECKS: tuple[tuple[str, Callable[..., tuple[Any, ...]]], ...] = (
    ("数据库", DiagnosticsService._database),
    ("磁盘空间", DiagnosticsService._disk),
    ("备份", DiagnosticsService._backup),
    ("角色图片", DiagnosticsService._images),
    ("群成员名单", DiagnosticsService._members),
    ("卡片渲染", DiagnosticsService._cards),
    ("AI 模型", DiagnosticsService._models),
    ("群通知", DiagnosticsService._notifications),
    ("依赖", DiagnosticsService._dependencies),
)
