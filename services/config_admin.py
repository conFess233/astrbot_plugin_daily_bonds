"""管理端配置读写：全局与群级配置、批量传图默认设置。"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from sqlite3 import Connection
from typing import Any

from ..models.errors import ConfigurationError, InvalidInputError
from .config_schema import check_scope_override
from .message_templates import template_fields
from .message_usage import message_defaults, message_usage
from .plans import (
    AuditEntry,
    PlanContext,
    PlanDraft,
    PlanKind,
    PlanOutcome,
    change,
    describe_scope,
    summarize,
)
from .settings import effective_config, validate_config
from .storage import SQLiteStorage


class ConfigAdminService:
    """``llm`` 在运行时就绪后才可用，所以传入取值函数而不是实例。"""

    def __init__(self, storage: SQLiteStorage, llm: Callable[[], Any]) -> None:
        self.storage = storage
        self._llm = llm

    def plan_kinds(
        self,
        validate_batch_defaults: Callable[[Any], dict[str, Any]],
        after: Callable[[dict[str, Any]], Any],
    ) -> list[PlanKind]:
        def prepare_batch_defaults(
            context: PlanContext, params: Mapping[str, Any]
        ) -> PlanDraft:
            # 只替换这一节，其余配置以服务端当前值为准，不受页面上未保存草稿影响。
            draft, _revision = self.storage.get_settings()
            draft["batch_import"] = validate_batch_defaults(params.get("settings"))
            return self.prepare(context, {**params, "scope_id": None, "draft": draft})

        return [
            PlanKind("config.save", self.prepare, apply=self.apply, after=after),
            PlanKind(
                "config.batch_defaults",
                prepare_batch_defaults,
                apply=self.apply,
                after=after,
            ),
        ]

    def view(self, scope_id: int | None, now: int) -> dict[str, Any]:
        global_value, global_revision = self.storage.get_settings()
        if scope_id is None:
            value, revision, override = global_value, global_revision, None
        else:
            value, revision = self.storage.get_settings(scope_id)
            override = self._stored_override(scope_id)
        return {
            "scope_id": scope_id,
            "global": global_value,
            "override": override,
            "effective": value,
            "template_fields": template_fields(),
            # 回复模板页：默认文案用于“只看已修改”，次数为近 7 天触发次数。
            "message_defaults": message_defaults(),
            "message_usage": message_usage(self.storage, scope_id, now),
            "revision": {"global": global_revision, "scope": revision},
        }

    def prepare(self, _context: PlanContext, params: Mapping[str, Any]) -> PlanDraft:
        scope_id = params.get("scope_id")
        expected = params.get("expected_revision")
        if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
            raise ValueError("expected_revision 必须是非负整数。")
        before, _revision = self.storage.get_settings(scope_id)
        stored, effective = self._draft(scope_id, params)
        self._check_llm_references(effective)
        affected = self._affected_scopes(scope_id, effective)
        with self.storage.read() as db:
            scope = describe_scope(db, scope_id) if scope_id is not None else None
        changes = [
            change(path, old, new) for path, old, new in _differences(before, effective)
        ]
        return PlanDraft(
            summary=summarize(
                "保存群配置" if scope else "保存全局配置",
                scope=scope,
                changes=changes,
                notes=[]
                if scope
                else [f"影响 {len(affected)} 个已记录的群；群里单独设置过的项不变。"],
            ),
            data={
                "scope_id": scope_id,
                "stored": stored,
                "expected_revision": expected,
                "paths": [item["field"] for item in changes],
            },
            details={"affected_scopes": affected},
            scope_id=scope_id,
        )

    def apply(
        self,
        db: Connection,
        context: PlanContext,
        data: dict[str, Any],
        _choices: Mapping[str, Any],
    ) -> PlanOutcome:
        scope_id = data["scope_id"]
        revision = self.storage.write_settings(
            db,
            scope_id,
            data["stored"],
            expected_revision=data["expected_revision"],
            now=context.now,
            updated_by=context.actor,
        )
        global_revision = revision
        if scope_id is not None:
            row = db.execute(
                "SELECT revision FROM settings WHERE scope_key='global'"
            ).fetchone()
            global_revision = int(row["revision"]) if row else 0
        return PlanOutcome(
            {
                "scope_id": scope_id,
                "revision": {"global": global_revision, "scope": revision},
            },
            AuditEntry(
                "config.save",
                "settings",
                "global" if scope_id is None else f"scope:{scope_id}",
                {"revision": revision, "paths": data["paths"]},
            ),
        )

    def _draft(
        self, scope_id: int | None, params: Mapping[str, Any]
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """返回（要存的内容, 生效配置）；群级只存与全局不同或明确覆盖的部分。"""

        draft = params.get("draft")
        if not isinstance(draft, dict):
            raise InvalidInputError("draft 必须是完整配置对象。")
        if scope_id is None:
            validate_config(draft)
            return draft, draft
        global_value, _ = self.storage.get_settings()
        override = params.get("override")
        if override is None:
            override = _sparse_diff(global_value, draft)
        elif not isinstance(override, dict):
            raise ConfigurationError("群覆盖必须是对象。")
        elif effective_config(global_value, override) != draft:
            raise ConfigurationError("群覆盖与配置草稿不一致，请刷新后重试。")
        check_scope_override(override)
        effective = effective_config(global_value, override)
        validate_config(effective)
        return override, effective

    def _stored_override(self, scope_id: int) -> dict[str, Any]:
        with self.storage.read() as db:
            row = db.execute(
                "SELECT value_json FROM settings WHERE scope_key=?",
                (f"scope:{scope_id}",),
            ).fetchone()
        return json.loads(row["value_json"]) if row else {}

    def _check_llm_references(self, config: Mapping[str, Any]) -> None:
        """指定的模型与人格必须存在于宿主中；宿主列表读不到时不阻止保存。"""

        llm = self._llm()
        if llm is None:
            return
        settings = config["llm"]
        if settings["provider_mode"] == "custom":
            known = {item["id"] for item in llm.list_providers()}
            missing = [item for item in settings["provider_ids"] if item not in known]
            if known and missing:
                raise ConfigurationError(f"宿主中没有这些模型：{'、'.join(missing)}")
        if settings["persona_mode"] == "custom":
            personas = set(llm.list_personas())
            if personas and settings["persona_id"] not in personas:
                raise ConfigurationError(f"宿主中没有人格：{settings['persona_id']}")

    def _affected_scopes(
        self, scope_id: int | None, effective: Mapping[str, Any]
    ) -> list[int]:
        """全局改动还要与每个群的覆盖合成后仍然合法，否则那个群会读不出配置。"""

        if scope_id is not None:
            return [scope_id]
        with self.storage.read() as db:
            scope_ids = [
                int(row[0]) for row in db.execute("SELECT id FROM scopes ORDER BY id")
            ]
        for item in scope_ids:
            validate_config(effective_config(effective, self._stored_override(item)))
        return scope_ids


def _differences(
    before: Mapping[str, Any], after: Mapping[str, Any], prefix: str = ""
) -> list[tuple[str, Any, Any]]:
    result: list[tuple[str, Any, Any]] = []
    for key in before.keys() | after.keys():
        path = f"{prefix}{key}"
        old, new = before.get(key), after.get(key)
        if isinstance(old, dict) and isinstance(new, dict):
            result.extend(_differences(old, new, f"{path}."))
        elif old != new:
            result.append((path, old, new))
    return sorted(result, key=lambda item: item[0])


def _sparse_diff(base: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
    if set(base) != set(value):
        raise ConfigurationError("配置字段与当前版本不匹配。请刷新管理页后重试。")
    difference: dict[str, Any] = {}
    for key, base_value in base.items():
        changed = value[key]
        if isinstance(base_value, dict) and isinstance(changed, dict):
            nested = _sparse_diff(base_value, changed)
            if nested:
                difference[key] = nested
        elif changed != base_value:
            difference[key] = changed
    return difference
