"""短时维护模式：核对与恢复备份期间暂停群内写入，超时自动恢复。

暂停的写入：消息统计、玩法指令、到期处理与通知、历史清理、AI 评估。
只存在于内存；重载插件后自然解除。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from .plans import PlanContext, PlanDraft, PlanKind, PlanOutcome

REVIEW_SECONDS = 600
# 替换数据本身的上限；正常在几十秒内完成，完成或失败都会立即解除。
COMMIT_SECONDS = 1800


class ServicePause:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._until = 0.0

    @property
    def active(self) -> bool:
        return time.monotonic() < self._until

    def begin(self, seconds: int) -> None:
        with self._lock:
            self._until = time.monotonic() + seconds

    def end(self) -> None:
        with self._lock:
            self._until = 0.0

    def status(self) -> dict[str, Any]:
        remaining = max(0, int(self._until - time.monotonic()))
        return {"active": remaining > 0, "remaining_seconds": remaining}

    def wrap(self, kind: PlanKind, *, during_review: bool) -> PlanKind:
        """提交期间暂停写入；``during_review`` 时从核对开始，到提交、取消或超时为止。

        恢复备份要求核对后数据没有变化，否则核对结果作废；群里持续有消息时，
        不暂停就几乎无法提交。
        """

        prepare, run = kind.prepare, kind.run
        assert run is not None

        def prepare_paused(
            context: PlanContext, params: Mapping[str, Any]
        ) -> PlanDraft:
            self.begin(COMMIT_SECONDS)
            try:
                draft: PlanDraft = prepare(context, params)  # type: ignore[assignment]
            except BaseException:
                self.end()
                raise
            self.begin(REVIEW_SECONDS)
            return draft

        def run_paused(
            context: PlanContext, data: dict[str, Any], choices: Mapping[str, Any]
        ) -> PlanOutcome:
            self.begin(COMMIT_SECONDS)
            try:
                return run(context, data, choices)  # type: ignore[return-value]
            finally:
                self.end()

        return replace(
            kind,
            prepare=prepare_paused if during_review else prepare,
            run=run_paused,
        )
