"""备份目录：列出、定位与清理备份文件，并记住每个备份最近一次校验的结果。"""

from __future__ import annotations

import json
import re
import threading
from pathlib import Path
from typing import Any

_CHECKS = "checks.json"
# 文件名模式 →（来源, 是否完整备份）。各类分别按时间保留最新的若干份。
_KINDS = (
    ("automatic-*.zip", "before_restore", True),
    ("[0-9]*.zip", "manual", True),
    ("pre-migration-*.sqlite3", "before_upgrade", False),
    ("pre-import-*.sqlite3", "before_import", False),
)
_NAME = re.compile(
    r"(?:automatic-|[0-9])[\w-]*\.zip|pre-(?:migration|import)-[\w.-]+\.sqlite3"
)


class BackupStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self._lock = threading.Lock()

    def path(self, name: Any) -> Path | None:
        """只接受本插件自己的命名，文件不存在时返回 None。"""

        if not isinstance(name, str) or not _NAME.fullmatch(name):
            return None
        path = self.root / name
        return path if path.is_file() and not path.is_symlink() else None

    def list(self) -> list[dict[str, Any]]:
        checks = self._checks()
        items = []
        for pattern, kind, complete in _KINDS:
            for path in self._files(pattern):
                stat = path.stat()
                items.append(
                    {
                        "name": path.name,
                        "kind": kind,
                        "complete": complete,
                        "bytes": stat.st_size,
                        "created_at": int(stat.st_mtime),
                        "check": checks.get(path.name),
                    }
                )
        return sorted(
            items, key=lambda item: (item["created_at"], item["name"]), reverse=True
        )

    def record(self, name: str, check: dict[str, Any]) -> None:
        with self._lock:
            checks = {
                key: value
                for key, value in self._checks().items()
                if (self.root / key).is_file()
            }
            checks[name] = check
            target = self.root / _CHECKS
            temporary = target.with_suffix(".tmp")
            temporary.write_text(
                json.dumps(checks, ensure_ascii=False), encoding="utf-8"
            )
            temporary.replace(target)

    def prune(self, keep_count: int) -> int:
        keep_count = min(100, max(1, int(keep_count)))
        removed = 0
        for pattern, _kind, _complete in _KINDS:
            files = sorted(
                self._files(pattern),
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
            for path in files[keep_count:]:
                path.unlink(missing_ok=True)
                removed += 1
        return removed

    def _files(self, pattern: str) -> list[Path]:
        if not self.root.is_dir():
            return []
        return [path for path in self.root.glob(pattern) if self.path(path.name)]

    def _checks(self) -> dict[str, dict[str, Any]]:
        """校验记录只是提示；文件缺失或损坏时当作没有校验过。"""

        try:
            value = json.loads((self.root / _CHECKS).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}
