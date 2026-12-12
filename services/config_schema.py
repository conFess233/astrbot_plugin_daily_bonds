"""配置字段声明：默认值、类型、范围、可选值与群级覆盖范围的唯一来源。

名称、说明与显示条件在 ``config_text`` 中按同一路径声明。

默认配置、逐字段校验、群覆盖规则和管理页的表单描述都从 ``FIELDS`` 推导。
跨字段的约束（例如 ``base <= maximum``）在 ``settings.validate_config`` 中检查。
回复文案的默认值数量多、属于内容数据，放在 ``resources/defaults/messages.json``。
"""

from __future__ import annotations

import copy
import functools
import json
import math
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..models.errors import ConfigurationError
from .config_text import ACTION_LABELS, FIELD_TEXTS, MODE_LABELS, section_of

_DEFAULTS_DIR = Path(__file__).resolve().parents[1] / "resources" / "defaults"
MESSAGES_PATH = _DEFAULTS_DIR / "messages.json"
MESSAGE_LABELS_PATH = _DEFAULTS_DIR / "message_labels.json"

Kind = Literal[
    "bool",
    "int",
    "number",
    "text",
    "enum",
    "timezone",
    "clock",
    "text_list",
    "qq_list",
    "group_list",
    "pool_ids",
    "pool_id",
    "provider_ids",
    "keyword_list",
    "keywords",
    "messages",
]


@dataclass(frozen=True, slots=True)
class Field:
    """一个配置项。``scope="global"`` 表示只能在全局配置里设置。"""

    path: str
    kind: Kind
    default: Any
    minimum: float | None = None
    maximum: float | None = None
    choices: tuple[str, ...] = ()
    scope: Literal["group", "global"] = "group"
    max_length: int | None = None
    error: str = ""

    def to_json(self) -> dict[str, Any]:
        """管理页渲染表单用的描述（不含回复文案与指令别名的默认值）。"""

        data: dict[str, Any] = {
            "path": self.path,
            "kind": self.kind,
            "scope": self.scope,
        }
        if self.kind not in {"messages", "keywords"}:
            data["default"] = self.default
        for key in ("minimum", "maximum", "max_length"):
            if getattr(self, key) is not None:
                data[key] = getattr(self, key)
        if self.choices:
            data["choices"] = list(self.choices)
        text = FIELD_TEXTS[self.path]
        data["label"] = text.label
        data["section"] = section_of(self.path)
        if text.hint:
            data["hint"] = text.hint
        if text.unit:
            data["unit"] = text.unit
        if text.advanced:
            data["advanced"] = True
        if text.options:
            data["options"] = [list(option) for option in text.options]
        if text.when:
            data["when"] = [condition.to_json() for condition in text.when]
        return data


# 指令动作与默认别名；动作集合以此为准。
DEFAULT_KEYWORDS: dict[str, list[str]] = {
    "draw_wife": ["今日老婆"],
    "draw_husband": ["今日老公"],
    "draw_member": ["娶群友"],
    "steal_wife": ["抢老婆"],
    "steal_husband": ["抢老公"],
    "steal_member": ["抢群友"],
    "force_member": ["强娶"],
    "gift_wife": ["送老婆"],
    "gift_husband": ["送老公"],
    "gift_member": ["送群友"],
    "divorce_character": ["离婚"],
    "divorce_wife": ["离婚老婆"],
    "divorce_husband": ["离婚老公"],
    "divorce_member": ["踹群友", "离婚群友"],
    "list_characters": ["老婆列表"],
    "list_husband": ["老公列表"],
    "list_members": ["群友列表"],
    "rank_intimacy": ["亲密度排行"],
    "rank_my_intimacy": ["我的亲密度排行"],
    "rank_activity": ["活跃度排行"],
    "rank_force": ["被强娶排行", "强娶排行"],
    "gift_accept": ["接受赠送"],
    "gift_reject": ["拒绝赠送"],
    "gift_cancel": ["取消赠送"],
    "query_affection": ["查询好感度"],
    "my_status": ["我的姻缘"],
    "help": ["姻缘帮助"],
    "my_collection": ["我的图鉴"],
    "character_info": ["角色信息"],
    "group_stats": ["本群统计"],
    "character_list": ["角色列表"],
    "group_rules": ["姻缘规则"],
    "my_settings": ["姻缘设置"],
}
ACTIONS: tuple[str, ...] = tuple(DEFAULT_KEYWORDS)
MODES = ("wife", "husband", "member")
RENDER_TYPES = ("draw", "status", "help", "list", "rank", "affection", "collection")
_ACCESS_MODES = ("unrestricted", "blacklist", "whitelist")


def _bool(path: str, default: bool, **extra: Any) -> Field:
    return Field(path, "bool", default, **extra)


def _int(path: str, default: int, minimum: int, maximum: int, **extra: Any) -> Field:
    return Field(path, "int", default, minimum, maximum, **extra)


def _number(
    path: str,
    default: float,
    minimum: float | None = None,
    maximum: float | None = None,
    **extra: Any,
) -> Field:
    return Field(path, "number", float(default), minimum, maximum, **extra)


def _enum(path: str, default: str, choices: tuple[str, ...], **extra: Any) -> Field:
    return Field(path, "enum", default, choices=choices, **extra)


def _text(path: str, default: str, max_length: int, **extra: Any) -> Field:
    return Field(path, "text", default, max_length=max_length, **extra)


def _mode_fields(mode: str) -> Iterator[Field]:
    at = f"modes.{mode}."
    yield _bool(at + "enabled", True)
    yield _int(at + "capacity", 1, 1, 100)
    yield _bool(at + "steal_enabled", True)
    yield _int(at + "steal_attempt_limit", 3, 0, 100000)
    yield _int(at + "steal_cooldown_seconds", 60, 0, 86400)
    yield _number(at + "steal_probability", 0.3, 0, 1)
    yield _int(at + "stolen_limit", 1, 0, 100000)
    yield _bool(at + "gift_enabled", True)
    yield _enum(
        at + "gift_mode",
        "direct",
        ("direct", "confirm"),
        error=f"modes.{mode}.gift_mode 无效",
    )
    yield _int(at + "gift_timeout_seconds", 60, 1, 86400)
    yield _bool(at + "divorce_enabled", True)
    yield _int(at + "divorce_limit", 1, 0, 100000)
    if mode != "member":
        yield Field(at + "pool_ids", "pool_ids", [f"wuwa_{mode}"])
        yield _bool(at + "designated_unique", True)
        yield _int(at + "designated_limit", 1, 0, 100)
    yield _number(at + "steal_intimacy_bonus", 0.0, 0, 1)
    yield _number(at + "steal_probability_max", 0.9, 0, 1)
    if mode == "member":
        yield _int(at + "force_limit", 1, 0, 100)
        yield _number(at + "force_probability", 0.2, 0, 1)
        yield _number(at + "force_intimacy_bonus", 0.001, 0, 1)
        yield _number(at + "force_probability_max", 0.8, 0, 1)
        yield _number(at + "force_pity_step", 0.05, 0, 1)


def _sentiment_fields() -> Iterator[Field]:
    at = "sentiment."
    yield _bool(at + "enabled", False)
    yield _enum(at + "mode", "bidirectional", ("bidirectional", "positive_only"))
    yield _text(
        at + "extra_prompt", "", 1000, error="sentiment.extra_prompt 最多 1000 字符"
    )
    yield _int(at + "daily_cap", 10, 0, 100000)
    yield _int(at + "base_points", 1, 0, 100)
    yield _number(at + "attitude_factor", 1.0, 0, 100)
    yield _number(at + "passive_ratio", 0.0, 0, 1)
    yield _number(at + "min_confidence", 0.5, 0, 1)
    yield _int(at + "diminish_after", 5, 0, 100000)
    yield _bool(at + "send_names", True)
    yield _int(at + "name_min_chars", 3, 1, 32)
    yield _int(at + "adjacency_seconds", 60, 0, 600)
    yield _int(at + "min_chars", 2, 0, 50)
    for name, default, low, high in (
        ("batch_interval_seconds", 1800, 60, 86400),
        ("batch_max_messages", 20, 5, 200),
        ("call_timeout_seconds", 45, 5, 300),
        ("buffer_max_messages", 200, 10, 1000),
        ("global_buffer_max_messages", 5000, 100, 100000),
        ("context_messages", 5, 0, 50),
        ("message_max_chars", 200, 20, 1000),
    ):
        yield _int(at + name, default, low, high, scope="global")


# 聊天模型查询工具的各类查询；工具参数与开关共用这份名单。
TOOL_ACTIONS = (
    "status",
    "lookup",
    "pair",
    "ranking",
    "recent",
    "catalog",
    "collection",
    "rules",
)


def _resource_fields() -> Iterator[Field]:
    for name, default, low, high in (
        ("http_timeout_seconds", 15, 1, 120),
        ("image_max_bytes", 10485760, 1, 52428800),
        ("image_max_pixels", 24000000, 1, 100000000),
        ("import_max_bytes", 209715200, 1, 1073741824),
        ("import_max_entries", 5000, 1, 50000),
        ("import_max_expanded_bytes", 524288000, 1, 2147483648),
        ("restore_max_bytes", 2147483648, 1, 4000000000),
        ("restore_max_entries", 50000, 1, 60000),
        ("restore_max_expanded_bytes", 4294967296, 1, 17179869184),
        ("text_chunk_chars", 1500, 100, 4000),
        ("pending_invites_per_user", 20, 1, 100),
        ("avatar_cache_ttl_seconds", 86400, 0, 604800),
        ("avatar_cache_max_entries", 5000, 1, 100000),
        ("dedupe_retention_days", 30, 1, 365),
        ("backup_keep_count", 5, 1, 100),
        ("download_concurrency", 4, 1, 16),
    ):
        yield _int(f"resources.{name}", default, low, high, scope="global")


def _fields() -> Iterator[Field]:
    yield _int(
        "schema_version", 2, 2, 2, scope="global", error="schema_version 必须为 2"
    )
    yield _bool("enabled", True)
    yield _enum("access.groups.mode", "unrestricted", _ACCESS_MODES, scope="global")
    yield Field("access.groups.ids", "group_list", [], scope="global")
    yield _enum("access.users.mode", "unrestricted", _ACCESS_MODES)
    yield Field("access.users.ids", "qq_list", [])
    yield Field("access.extra_bot_ids", "qq_list", [])
    yield Field("access.extra_admin_ids", "qq_list", [], scope="global")
    yield Field("reset.timezone", "timezone", "Asia/Shanghai")
    yield Field("reset.time", "clock", "00:00")
    yield _bool("commands.allow_bare", True)
    yield _bool("commands.allow_leading_bot_mention", True)
    yield _bool("commands.allow_host_prefix", True)
    yield Field("commands.extra_prefixes", "text_list", [])
    yield _int("commands.cooldown_seconds", 3, 0, 86400)
    yield Field("commands.keywords", "keywords", DEFAULT_KEYWORDS)
    for mode in MODES:
        yield from _mode_fields(mode)
    yield _bool("statistics.intimacy_enabled", True)
    yield _bool("statistics.activity_enabled", True)
    for name, default in (
        ("mention_active_points", 2),
        ("mention_passive_points", 1),
        ("reply_active_points", 2),
        ("reply_passive_points", 1),
        ("poke_active_points", 2),
        ("poke_passive_points", 1),
    ):
        yield _int(f"statistics.{name}", default, 0, 100000)
    yield _int("statistics.activity_window_days", 7, 1, 365)
    yield _int("statistics.intimacy_decay_percent", 0, 0, 100)
    yield _int("statistics.intimacy_decay_idle_days", 7, 0, 365)
    # base、maximum、activity_floor 的范围由跨字段规则检查。
    yield _number("weights.base", 1.0)
    yield _number("weights.per_intimacy_point", 0.01, 0, 1000000)
    yield _number("weights.maximum", 5.0)
    yield _enum(
        "weights.curve",
        "log",
        ("log", "linear"),
        error="weights.curve 必须是 log 或 linear",
    )
    yield _int("weights.log_full_points", 2000, 1, 1000000)
    yield _number("weights.activity_floor", 0.2)
    yield _bool("display.pagination_enabled", True)
    yield _int("display.page_size", 10, 1, 100)
    yield _bool("display.intimacy_rank_enabled", True)
    yield _bool("display.activity_rank_enabled", True)
    yield _bool("display.force_rank_enabled", True)
    yield _int("display.rank_merge_rows", 50, 1, 100)
    yield _int("members.cache_ttl_seconds", 300, 0, 86400)
    yield Field("messages", "messages", None)
    yield _enum("llm.provider_mode", "follow", ("follow", "custom"))
    yield Field("llm.provider_ids", "provider_ids", [])
    yield _enum("llm.persona_mode", "follow", ("follow", "custom", "none"))
    yield _text(
        "llm.persona_id",
        "",
        200,
        error="llm.persona_id 必须是最多 200 字符的文本",
    )
    yield _int("llm.total_timeout_seconds", 8, 1, 60, scope="global")
    yield _int("llm.call_timeout_seconds", 5, 1, 60, scope="global")
    yield _int("llm.max_concurrency", 2, 1, 16, scope="global")
    yield _int("llm.group_calls_per_minute", 10, 1, 600)
    yield _text(
        "llm_replies.system_prompt",
        "",
        3000,
        error="llm_replies.system_prompt 最多 3000 字符",
    )
    yield _text(
        "llm_replies.style_prompt",
        "",
        1000,
        error="llm_replies.style_prompt 最多 1000 字符",
    )
    yield _bool("llm_replies.use_examples", False)
    yield _int("llm_replies.max_chars", 80, 10, 500)
    yield from _sentiment_fields()
    yield _bool("llm_tool.enabled", True, scope="global")
    yield _bool("llm_tool.others_intimacy", False)
    for action in TOOL_ACTIONS:
        yield _bool(f"llm_tool.actions.{action}", True)
    yield _int("history.retention_days", 30, 1, 3650, scope="global")
    yield from _resource_fields()
    yield Field(
        "batch_import.male_keywords", "keyword_list", ["男", "male"], scope="global"
    )
    yield Field(
        "batch_import.female_keywords", "keyword_list", ["女", "female"], scope="global"
    )
    yield Field("batch_import.male_pool_id", "pool_id", "", scope="global")
    yield Field("batch_import.female_pool_id", "pool_id", "", scope="global")
    yield _enum("render.mode", "card", ("card", "text"))
    yield _bool("render.quote_default", False)
    for kind in RENDER_TYPES:
        yield _enum(f"render.types.{kind}", "inherit", ("inherit", "card", "text"))


FIELDS: tuple[Field, ...] = tuple(_fields())
FIELD_BY_PATH: dict[str, Field] = {field.path: field for field in FIELDS}


def _put(tree: dict[str, Any], path: str, value: Any) -> None:
    *parents, leaf = path.split(".")
    for part in parents:
        tree = tree.setdefault(part, {})
    tree[leaf] = value


def _build_defaults() -> dict[str, Any]:
    messages = json.loads(MESSAGES_PATH.read_text(encoding="utf-8"))
    tree: dict[str, Any] = {}
    for field in FIELDS:
        _put(tree, field.path, messages if field.kind == "messages" else field.default)
    return tree


_DEFAULTS = _build_defaults()


def defaults() -> dict[str, Any]:
    """完整默认配置的独立副本。"""

    return copy.deepcopy(_DEFAULTS)


def shared_defaults() -> Mapping[str, Any]:
    """只读的默认配置，供校验与比较使用；调用方不得修改。"""

    return _DEFAULTS


def _groups(path: str) -> tuple[str, ...]:
    return tuple(path.split("."))


def _global_parts() -> tuple[frozenset[str], dict[str, frozenset[str]]]:
    """按字段声明推导群覆盖可写的顶层字段，以及其中只能全局设置的二级字段。"""

    by_section: dict[str, dict[str, set[str]]] = {}
    for field in FIELDS:
        parts = _groups(field.path)
        child = parts[1] if len(parts) > 1 else ""
        by_section.setdefault(parts[0], {}).setdefault(child, set()).add(field.scope)
    overridable = frozenset(
        section
        for section, children in by_section.items()
        if any("group" in scopes for scopes in children.values())
    )
    global_only = {
        section: frozenset(
            child for child, scopes in children.items() if scopes == {"global"}
        )
        for section, children in by_section.items()
        if section in overridable
    }
    return overridable, {key: value for key, value in global_only.items() if value}


SCOPE_OVERRIDABLE, GLOBAL_ONLY_FIELDS = _global_parts()


def check_scope_override(value: Mapping[str, Any]) -> None:
    """群覆盖只能写可群级设置的字段。"""

    if set(value) - SCOPE_OVERRIDABLE:
        raise ConfigurationError("群覆盖包含仅允许全局设置的字段。")
    for section, fields in GLOBAL_ONLY_FIELDS.items():
        part = value.get(section)
        if isinstance(part, Mapping) and set(part) & fields:
            if section == "access":
                raise ConfigurationError("群覆盖只能设置用户规则和补充机器人名单。")
            raise ConfigurationError(f"群覆盖不能设置 {section} 的全局资源参数。")


def describe() -> list[dict[str, Any]]:
    """全部字段的描述，供管理页按声明渲染表单。"""

    return [field.to_json() for field in FIELDS]


@functools.lru_cache(maxsize=1)
def message_labels() -> dict[str, Any]:
    """回复文案的名称、分类与发送时机；调用方不得修改。"""

    return json.loads(MESSAGE_LABELS_PATH.read_text(encoding="utf-8"))


_MESSAGE_PARTS = {
    "text": "",
    "alternatives": "其余文案",
    "enabled": "是否发送",
    "quote": "引用方式",
    "llm": "AI 生成",
    "llm_prompt": "AI 提示词",
}


def label_for(path: str) -> str:
    """任意配置路径（含单条文案与指令别名）在页面和计划摘要里的名称。"""

    parts = path.split(".")
    if parts[0] == "messages" and len(parts) > 2:
        entry = message_labels().get(parts[1], {}).get(parts[2])
        name = entry["label"] if entry else parts[2]
        part = _MESSAGE_PARTS.get(parts[3], parts[3]) if len(parts) > 3 else ""
        return f"回复“{name}”{f' · {part}' if part else ''}"
    if path.startswith("commands.keywords."):
        return f"{ACTION_LABELS.get(parts[-1], parts[-1])} · 关键词"
    text = FIELD_TEXTS.get(path)
    if text is None:
        return path
    if parts[0] == "modes":
        return f"{MODE_LABELS[parts[1]]} · {text.label}"
    if path.startswith("render.types."):
        return f"回复形式 · {text.label}"
    return text.label


def shown_value(path: str, value: Any) -> Any:
    """计划摘要里显示的值：可选项换成名称，百分比与单位写全，名单写成文字。"""

    text = FIELD_TEXTS.get(path)
    if isinstance(value, bool):
        return "开启" if value else "关闭"
    if path.endswith(".quote"):
        return {"default": "跟随默认", "on": "引用", "off": "不引用"}.get(value, value)
    if text is not None:
        if text.options:
            return dict(text.options).get(value, value)
        if text.unit == "%" and isinstance(value, float):
            return f"{value * 100:g}%"
        if text.unit and isinstance(value, (int, float)):
            return f"{value:g}{'' if text.unit == '%' else ' '}{text.unit}"
    if path == "access.groups.ids" and isinstance(value, list):
        return [f"群 {item['group_id']}（机器人 {item['self_id']}）" for item in value]
    return value


def value_at(config: Mapping[str, Any], path: str) -> Any:
    current: Any = config
    for part in path.split("."):
        current = current[part]
    return current


def check_field(field: Field, value: Any) -> None:
    """检查单个字段的类型、范围与格式；结构与类型错误由调用方先行检查。"""

    path = field.path
    kind = field.kind
    if kind == "bool":
        if not isinstance(value, bool):
            raise ConfigurationError(f"配置字段类型错误：config.{path}")
    elif kind == "int":
        if (
            not isinstance(value, int)
            or isinstance(value, bool)
            or not field.minimum <= value <= field.maximum  # type: ignore[operator]
        ):
            raise ConfigurationError(
                field.error or f"{path} 必须是 {field.minimum}～{field.maximum} 的整数"
            )
    elif kind == "number":
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
        ):
            raise ConfigurationError(f"{path} 必须是有限数值")
        if field.minimum is not None and not (
            field.minimum <= value <= field.maximum  # type: ignore[operator]
        ):
            raise ConfigurationError(
                field.error
                or f"{path} 必须在 {field.minimum:g}～{field.maximum:g} 之间"
            )
    elif kind == "enum":
        if not isinstance(value, str) or value not in field.choices:
            raise ConfigurationError(
                field.error
                or f"{path} 必须为以下值之一：{', '.join(sorted(field.choices))}"
            )
    elif kind == "text":
        if not isinstance(value, str) or len(value) > (field.max_length or 0):
            raise ConfigurationError(
                field.error or f"{path} 最多 {field.max_length} 字符"
            )
    elif kind == "timezone":
        if not isinstance(value, str):
            raise ConfigurationError(f"{path} 必须是 IANA 时区名称")
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ConfigurationError(f"无效的 IANA 时区：{value}") from exc
    elif kind == "clock":
        if not isinstance(value, str) or not re.fullmatch(
            r"(?:[01]\d|2[0-3]):[0-5]\d", value
        ):
            raise ConfigurationError(f"{path} 必须使用 HH:mm 格式")
    elif kind == "group_list":
        _check_group_list(path, value)
    elif kind in {"text_list", "qq_list"}:
        _check_string_list(path, value)
        if kind == "qq_list" and any(not item.isdecimal() for item in value):
            raise ConfigurationError("用户和机器人名单必须使用 QQ 数字字符串")
    elif kind == "pool_ids":
        if not isinstance(value, list) or any(
            not isinstance(pool, str) or not pool for pool in value
        ):
            raise ConfigurationError(f"{path} 必须是字符串数组")
        if len(value) != len(set(value)):
            raise ConfigurationError(f"{path} 不可重复")
    elif kind == "pool_id":
        if not isinstance(value, str) or (
            value and not re.fullmatch(r"[a-z0-9][a-z0-9._:-]{0,127}", value)
        ):
            raise ConfigurationError(f"{path} 必须为空或有效卡池 ID")
    elif kind == "provider_ids":
        if (
            not isinstance(value, list)
            or len(value) > 5
            or any(
                not isinstance(item, str) or not item.strip() or len(item) > 200
                for item in value
            )
        ):
            raise ConfigurationError(f"{path} 必须是最多 5 个非空模型 ID")
        if len(value) != len(set(value)):
            raise ConfigurationError(f"{path} 不可重复")
    elif kind == "keyword_list" and (
        not isinstance(value, list)
        or len(value) > 30
        or any(
            not isinstance(item, str) or not 1 <= len(item.strip()) <= 80
            for item in value
        )
    ):
        raise ConfigurationError(f"{path} 必须是最多30项、每项1～80字符的文本数组")


def _check_group_list(path: str, values: Any) -> None:
    """群名单每项是 {"self_id": 机器人号, "group_id": 群号}，都是数字字符串。"""

    if not isinstance(values, list) or any(
        not isinstance(item, Mapping)
        or set(item) != {"self_id", "group_id"}
        or not all(
            isinstance(item[key], str) and item[key].isdecimal()
            for key in ("self_id", "group_id")
        )
        for item in values
    ):
        raise ConfigurationError(
            f"{path} 每项必须是机器人号与群号（数字），例如 "
            '{"self_id": "123456", "group_id": "654321"}'
        )
    keys = [(item["self_id"], item["group_id"]) for item in values]
    if len(keys) != len(set(keys)):
        raise ConfigurationError(f"{path} 不可包含重复项")


def _check_string_list(path: str, values: Any) -> None:
    if not isinstance(values, list) or any(
        not isinstance(item, str) or not item.strip() for item in values
    ):
        raise ConfigurationError(f"{path} 必须是非空字符串组成的数组")
    if len(values) != len(set(values)):
        raise ConfigurationError(f"{path} 不可包含重复项")
