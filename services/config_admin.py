"""管理端配置读写：全局与群级配置、群配置复制与预设、批量传图默认设置。

页面只提交改动过的字段路径；服务端在当前值上套用，所以不会覆盖页面没有显示的内容。
"""

from __future__ import annotations

import copy
import json
from collections.abc import Callable, Iterable, Mapping
from sqlite3 import Connection
from typing import Any

from ..models.errors import ConfigurationError, InvalidInputError
from .config_schema import (
    ACTION_LABELS,
    check_scope_override,
    describe,
    label_for,
    message_labels,
    shared_defaults,
    shown_value,
)
from .config_text import MODE_LABELS, SECTIONS, section_of
from .message_templates import template_fields
from .message_usage import message_usage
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

_PRESET_NAME_LENGTH = 40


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
            settings = validate_batch_defaults(params.get("settings"))
            changes = {f"batch_import.{key}": value for key, value in settings.items()}
            return self.prepare(
                context, {**params, "scope_id": None, "changes": changes}
            )

        return [
            PlanKind("config.save", self.prepare, apply=self.apply, after=after),
            PlanKind(
                "config.batch_defaults",
                prepare_batch_defaults,
                apply=self.apply,
                after=after,
            ),
            PlanKind(
                "config.copy", self.prepare_copy, apply=self.apply_copy, after=after
            ),
            PlanKind(
                "config.preset_save", self.prepare_preset, apply=self.apply_preset
            ),
            PlanKind(
                "config.preset_delete",
                self.prepare_preset_delete,
                apply=self.apply_preset_delete,
            ),
        ]

    # --- 读取 ---

    @staticmethod
    def schema() -> dict[str, Any]:
        """管理页渲染表单所需的全部声明；运行期间不变，页面只读取一次。"""

        return {
            "fields": describe(),
            "sections": SECTIONS,
            "modes": MODE_LABELS,
            "actions": ACTION_LABELS,
            "messages": message_labels(),
            "message_defaults": shared_defaults()["messages"],
            "template_fields": template_fields(),
        }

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
            "override_items": override_items(override or {}),
            "effective": value,
            # 近 7 天各文案的触发次数。
            "message_usage": message_usage(self.storage, scope_id, now),
            "revision": {"global": global_revision, "scope": revision},
        }

    def presets(self) -> list[dict[str, Any]]:
        with self.storage.read() as db:
            rows = db.execute(
                "SELECT name,value_json,updated_at,updated_by FROM config_presets ORDER BY name"
            ).fetchall()
        return [
            {
                "name": str(row["name"]),
                "updated_at": int(row["updated_at"]),
                "updated_by": str(row["updated_by"]),
                "items": override_items(json.loads(row["value_json"])),
            }
            for row in rows
        ]

    def _stored_override(self, scope_id: int) -> dict[str, Any]:
        with self.storage.read() as db:
            row = db.execute(
                "SELECT value_json FROM settings WHERE scope_key=?",
                (f"scope:{scope_id}",),
            ).fetchone()
        return json.loads(row["value_json"]) if row else {}

    # --- 保存 ---

    def prepare(self, _context: PlanContext, params: Mapping[str, Any]) -> PlanDraft:
        scope_id = params.get("scope_id")
        expected = params.get("expected_revision")
        if isinstance(expected, bool) or not isinstance(expected, int) or expected < 0:
            raise ValueError("expected_revision 必须是非负整数。")
        before, _revision = self.storage.get_settings(scope_id)
        base = before if scope_id is None else self._stored_override(scope_id)
        stored = _with_changes(
            base, params.get("changes", {}), params.get("resets", []), scope_id
        )
        effective = self._effective(scope_id, stored)
        self._check_llm_references(effective)
        differences = _differences(before, effective)
        changes = [
            change(label_for(path), shown_value(path, old), shown_value(path, new))
            for path, old, new in differences
        ]
        impact: dict[str, Any] | None = None
        scope = None
        if scope_id is None:
            impact = self._impact(before, effective, [path for path, *_ in differences])
            notes = [_impact_note(impact)] if changes else []
        else:
            with self.storage.read() as db:
                scope = describe_scope(db, scope_id)
            notes = []
        if not changes:
            notes = ["生效的数值没有变化，只更新了“单独设置 / 跟随全局”的标记。"]
        return PlanDraft(
            summary=summarize(
                "保存群配置" if scope else "保存全局配置",
                scope=scope,
                changes=changes,
                notes=notes,
            ),
            data={
                "scope_id": scope_id,
                "stored": stored,
                "expected_revision": expected,
                "paths": [path for path, *_ in differences],
            },
            details={"impact": impact},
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

    def draft(self, scope_id: int | None, changes: Any, resets: Any) -> dict[str, Any]:
        """套用未保存改动后的生效配置，供试生成与预览使用；不写入。"""

        current, _revision = self.storage.get_settings(scope_id)
        if not changes and not resets:
            return current
        base = current if scope_id is None else self._stored_override(scope_id)
        return self._effective(scope_id, _with_changes(base, changes, resets, scope_id))

    def _effective(
        self, scope_id: int | None, stored: Mapping[str, Any]
    ) -> dict[str, Any]:
        if scope_id is None:
            validate_config(stored)
            return dict(stored)
        check_scope_override(stored)
        global_value, _ = self.storage.get_settings()
        return effective_config(global_value, stored)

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

    def _impact(
        self, before: Mapping[str, Any], after: Mapping[str, Any], paths: list[str]
    ) -> dict[str, Any]:
        """全局改动对每个群的实际影响：哪些群会变，哪些因为单独设置过而不变。

        同时检查与每个群的覆盖合成后仍然合法，否则那个群会读不出配置。
        """

        with self.storage.read() as db:
            scopes = [dict(row) for row in db.execute(_SCOPE_COLUMNS)]
        groups = []
        for scope in scopes:
            override = self._stored_override(int(scope["id"]))
            old = effective_config(before, override)
            new = effective_config(after, override)
            changed = [path for path, *_ in _differences(old, new)]
            kept = [path for path in paths if path not in changed]
            groups.append(
                {
                    "scope_id": int(scope["id"]),
                    "self_id": scope["self_id"],
                    "group_id": scope["group_id"],
                    "group_name": scope["group_name"],
                    "changed": [label_for(path) for path in changed],
                    "kept": [label_for(path) for path in kept],
                }
            )
        changed_count = sum(bool(item["changed"]) for item in groups)
        return {
            "checked": len(groups),
            "changed": changed_count,
            "unchanged": len(groups) - changed_count,
            "groups": groups,
        }

    # --- 复制与预设 ---

    def prepare_copy(
        self, _context: PlanContext, params: Mapping[str, Any]
    ) -> PlanDraft:
        """把一个群或预设的单独设置套用到其他群；可以只选部分分组。"""

        targets = params.get("targets")
        if (
            not isinstance(targets, list)
            or not 1 <= len(targets) <= 500
            or any(
                isinstance(item, bool) or not isinstance(item, int) for item in targets
            )
            or len(set(targets)) != len(targets)
        ):
            raise InvalidInputError("请选择要套用的群。")
        sections = params.get("sections") or list(SECTIONS)
        if not isinstance(sections, list) or set(sections) - set(SECTIONS):
            raise InvalidInputError("配置分组无效。")
        source_scope, preset = params.get("source_scope_id"), params.get("preset")
        if (source_scope is None) == (preset is None):
            raise InvalidInputError("请选择来源群或预设，二者只选其一。")
        with self.storage.read() as db:
            if preset is not None:
                source_name = f"预设“{preset}”"
                source = _preset_value(db, preset)
            else:
                source_name = scope_title(describe_scope(db, source_scope))
            names = [describe_scope(db, target) for target in targets]
            revisions = dict(
                db.execute("SELECT scope_key,revision FROM settings").fetchall()
            )
        if preset is None:
            if source_scope in targets:
                raise InvalidInputError("来源群不能同时是目标群。")
            source = self._stored_override(source_scope)
        chosen = {key: value for key, value in source.items() if _in(key, sections)}
        writes, changes = [], []
        for scope, target in zip(names, targets, strict=True):
            before, _ = self.storage.get_settings(target)
            kept = {
                key: value
                for key, value in self._stored_override(target).items()
                if not _in(key, sections)
            }
            stored = {**kept, **copy.deepcopy(chosen)}
            amount = len(_differences(before, self._effective(target, stored)))
            changes.append(change(scope_title(scope), None, f"{amount} 项数值变化"))
            writes.append(
                {
                    "scope_id": target,
                    "stored": stored,
                    "expected_revision": int(revisions.get(f"scope:{target}", 0)),
                }
            )
        items = override_items(chosen)
        return PlanDraft(
            summary=summarize(
                f"套用{source_name}的群配置",
                changes=changes,
                notes=[
                    f"分组：{'、'.join(SECTIONS[key] for key in SECTIONS if key in sections)}。",
                    "这些分组里，目标群原有的单独设置会被替换。",
                    f"来源有 {len(items)} 项单独设置。"
                    if items
                    else "来源在这些分组里没有单独设置，目标群会改为跟随全局。",
                ],
            ),
            data={"writes": writes, "source": source_name},
            details={"items": items},
        )

    def apply_copy(
        self,
        db: Connection,
        context: PlanContext,
        data: dict[str, Any],
        _choices: Mapping[str, Any],
    ) -> PlanOutcome:
        for write in data["writes"]:
            self.storage.write_settings(
                db,
                write["scope_id"],
                write["stored"],
                expected_revision=write["expected_revision"],
                now=context.now,
                updated_by=context.actor,
            )
        targets = [write["scope_id"] for write in data["writes"]]
        return PlanOutcome(
            {"scope_id": None, "targets": targets},
            AuditEntry(
                "config.copy",
                "settings",
                ",".join(f"scope:{item}" for item in targets)[:200],
                {"source": data["source"], "targets": targets},
            ),
        )

    def prepare_preset(
        self, _context: PlanContext, params: Mapping[str, Any]
    ) -> PlanDraft:
        name = params.get("name")
        if (
            not isinstance(name, str)
            or not name.strip()
            or len(name.strip()) > _PRESET_NAME_LENGTH
        ):
            raise InvalidInputError(f"预设名称须为 1～{_PRESET_NAME_LENGTH} 个字符。")
        name = name.strip()
        scope_id = params.get("scope_id")
        if scope_id is None:
            raise InvalidInputError("请选择要保存为预设的群。")
        value = self._stored_override(scope_id)
        if not value:
            raise InvalidInputError("这个群没有单独设置，没有内容可以保存为预设。")
        items = override_items(value)
        with self.storage.read() as db:
            scope = describe_scope(db, scope_id)
            exists = db.execute(
                "SELECT 1 FROM config_presets WHERE name=?", (name,)
            ).fetchone()
        return PlanDraft(
            summary=summarize(
                f"保存预设“{name}”",
                scope=scope,
                changes=[change("单独设置", None, f"{len(items)} 项")],
                notes=["同名预设会被替换。"] if exists else [],
            ),
            data={"name": name, "value": value},
            details={"items": items},
            scope_id=scope_id,
        )

    @staticmethod
    def apply_preset(
        db: Connection,
        context: PlanContext,
        data: dict[str, Any],
        _choices: Mapping[str, Any],
    ) -> PlanOutcome:
        db.execute(
            """INSERT INTO config_presets(name,value_json,updated_at,updated_by) VALUES(?,?,?,?)
               ON CONFLICT(name) DO UPDATE SET value_json=excluded.value_json,
               updated_at=excluded.updated_at,updated_by=excluded.updated_by""",
            (
                data["name"],
                json.dumps(data["value"], ensure_ascii=False),
                context.now,
                context.actor,
            ),
        )
        return PlanOutcome(
            {"name": data["name"]},
            AuditEntry("config.preset_save", "config_preset", data["name"], {}),
        )

    def prepare_preset_delete(
        self, _context: PlanContext, params: Mapping[str, Any]
    ) -> PlanDraft:
        name = params.get("name")
        with self.storage.read() as db:
            _preset_value(db, name)
        return PlanDraft(
            summary=summarize(f"删除预设“{name}”", notes=["已套用过的群不受影响。"]),
            data={"name": name},
        )

    @staticmethod
    def apply_preset_delete(
        db: Connection,
        _context: PlanContext,
        data: dict[str, Any],
        _choices: Mapping[str, Any],
    ) -> PlanOutcome:
        db.execute("DELETE FROM config_presets WHERE name=?", (data["name"],))
        return PlanOutcome(
            {"name": data["name"]},
            AuditEntry("config.preset_delete", "config_preset", data["name"], {}),
        )


_SCOPE_COLUMNS = "SELECT id,self_id,group_id,group_name FROM scopes WHERE merged_into IS NULL ORDER BY id"


def scope_title(scope: Mapping[str, Any]) -> str:
    name = scope.get("group_name")
    group = f"{name}（{scope['group_id']}）" if name else f"群 {scope['group_id']}"
    return f"{group} · 机器人 {scope['self_id']}"


def override_items(value: Mapping[str, Any]) -> list[dict[str, Any]]:
    """把一份群级覆盖列成“名称: 值”，供核对。"""

    return [
        {"path": path, "label": label_for(path), "value": shown_value(path, item)}
        for path, item in _leaves(value)
    ]


def _in(root: str, sections: Iterable[str]) -> bool:
    return section_of(root) in sections


def _preset_value(db: Connection, name: Any) -> dict[str, Any]:
    row = (
        db.execute(
            "SELECT value_json FROM config_presets WHERE name=?", (name,)
        ).fetchone()
        if isinstance(name, str)
        else None
    )
    if row is None:
        raise InvalidInputError("预设不存在，可能已被删除。")
    return json.loads(row["value_json"])


def _impact_note(impact: Mapping[str, Any]) -> str:
    if not impact["checked"]:
        return "还没有已记录的群；新加入的群会直接使用新配置。"
    note = f"{impact['changed']} 个群会随之变化"
    if impact["unchanged"]:
        note += f"，{impact['unchanged']} 个群单独设置过这些项，保持不变"
    return note + "。"


def _with_changes(
    base: Mapping[str, Any], changes: Any, resets: Any, scope_id: int | None
) -> dict[str, Any]:
    """在当前值上套用改动。群级的 ``resets`` 是恢复跟随全局，全局的是恢复默认值。"""

    if not isinstance(changes, Mapping) or any(
        not isinstance(path, str) for path in changes
    ):
        raise InvalidInputError("changes 必须是“字段路径: 值”的对象。")
    if not isinstance(resets, list) or any(
        not isinstance(path, str) for path in resets
    ):
        raise InvalidInputError("resets 必须是字段路径数组。")
    if set(changes) & set(resets):
        raise InvalidInputError("同一个字段不能同时修改和恢复。")
    if not changes and not resets:
        raise InvalidInputError("没有需要保存的改动。")
    result = copy.deepcopy(dict(base))
    for path in (*changes, *resets):
        _default_at(path)
    for path in resets:
        if scope_id is None:
            _put(result, path, copy.deepcopy(_default_at(path)))
        else:
            _remove(result, path.split("."))
    for path, value in changes.items():
        _put(result, path, copy.deepcopy(value))
    return result


def _default_at(path: str) -> Any:
    current: Any = shared_defaults()
    for part in path.split("."):
        if not isinstance(current, Mapping) or part not in current:
            raise ConfigurationError(f"没有这个配置项：{path}。请刷新管理页后重试。")
        current = current[part]
    if isinstance(current, Mapping):
        raise ConfigurationError(f"{path} 不是单个配置项。")
    return current


def _put(tree: dict[str, Any], path: str, value: Any) -> None:
    *parents, leaf = path.split(".")
    for part in parents:
        tree = tree.setdefault(part, {})
    tree[leaf] = value


def _remove(tree: dict[str, Any], parts: list[str]) -> None:
    """删除一个叶子，并清掉因此变空的上级。"""

    head, *rest = parts
    if not rest:
        tree.pop(head, None)
        return
    child = tree.get(head)
    if isinstance(child, dict):
        _remove(child, rest)
        if not child:
            del tree[head]


def _leaves(value: Mapping[str, Any], prefix: str = "") -> list[tuple[str, Any]]:
    result: list[tuple[str, Any]] = []
    for key, item in value.items():
        path = f"{prefix}{key}"
        if isinstance(item, Mapping):
            result.extend(_leaves(item, f"{path}."))
        else:
            result.append((path, item))
    return result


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
