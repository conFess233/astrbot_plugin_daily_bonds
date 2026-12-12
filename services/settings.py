"""领域配置：稀疏覆盖合成与服务端校验。

字段的默认值、类型、范围与群覆盖范围声明在 ``config_schema``；这里负责合成
与跨字段规则。
"""

from __future__ import annotations

import copy
import string
from collections.abc import Mapping
from typing import Any

from ..models.errors import ConfigurationError
from .config_schema import (
    ACTIONS,
    FIELDS,
    GLOBAL_ONLY_FIELDS,
    RENDER_TYPES,
    SCOPE_OVERRIDABLE,
    check_field,
    defaults,
    shared_defaults,
    value_at,
)
from .message_templates import validate_messages

__all__ = [
    "GLOBAL_ONLY_FIELDS",
    "RENDER_TYPES",
    "SCOPE_OVERRIDABLE",
    "default_config",
    "effective_config",
    "merge_sparse",
    "sparse_diff",
    "validate_config",
    "validate_keywords",
]

_FORMATTER = string.Formatter()


def default_config() -> dict[str, Any]:
    """返回全新副本，避免业务调用修改共享默认值。"""

    return defaults()


def merge_sparse(
    base: Mapping[str, Any], override: Mapping[str, Any], *, _path: str = ""
) -> dict[str, Any]:
    """递归合并对象；数组整体替换，null 不代表继承。"""

    result = copy.deepcopy(dict(base))
    for key, value in override.items():
        if key not in result:
            raise ConfigurationError(f"未知配置字段：{key}")
        if isinstance(result[key], dict) and isinstance(value, Mapping):
            result[key] = merge_sparse(
                result[key], value, _path=f"{_path}.{key}".strip(".")
            )
        elif isinstance(value, Mapping) and not isinstance(result[key], dict):
            raise ConfigurationError(f"配置字段类型错误：{key}")
        else:
            result[key] = copy.deepcopy(value)
    return result


def sparse_diff(base: Mapping[str, Any], value: Mapping[str, Any]) -> dict[str, Any]:
    """``value`` 相对 ``base`` 的稀疏差异：对象逐层比较，数组与标量整体比较。"""

    difference: dict[str, Any] = {}
    for key, changed in value.items():
        if key not in base:
            difference[key] = copy.deepcopy(changed)
            continue
        original = base[key]
        if isinstance(original, Mapping) and isinstance(changed, Mapping):
            nested = sparse_diff(original, changed)
            if nested:
                difference[key] = nested
        elif changed != original or isinstance(changed, bool) != isinstance(
            original, bool
        ):
            difference[key] = copy.deepcopy(changed)
    return difference


def effective_config(
    global_value: Mapping[str, Any], override: Mapping[str, Any] | None = None
) -> dict[str, Any]:
    """合成并验证一个不可共享的生效配置快照。"""

    config = merge_sparse(global_value, override or {})
    validate_config(config)
    return config


def validate_config(config: Mapping[str, Any]) -> None:
    """校验完整领域配置：结构、逐字段声明、跨字段规则和关键词冲突。"""

    template = shared_defaults()
    _check_shape(config, template, "config")
    for field in FIELDS:
        if field.kind not in {"keywords", "messages"}:
            check_field(field, value_at(config, field.path))

    weights = config["weights"]
    if not 0 < weights["base"] <= weights["maximum"] <= 1_000_000:
        raise ConfigurationError("weights 必须满足 0 < base <= maximum <= 1000000")
    if not 0 < weights["activity_floor"] <= 1:
        raise ConfigurationError("weights.activity_floor 必须在 (0,1] 之间")
    if (
        config["resources"]["import_max_expanded_bytes"]
        < config["resources"]["import_max_bytes"]
    ):
        raise ConfigurationError("导入展开上限不能小于上传上限")
    if (
        config["resources"]["restore_max_expanded_bytes"]
        < config["resources"]["restore_max_bytes"]
    ):
        raise ConfigurationError("备份恢复解压上限不能小于大小上限")
    _validate_llm(config)
    _validate_sentiment(config)
    validate_keywords(config["commands"]["keywords"])
    validate_messages(config["messages"], template["messages"])


def _validate_llm(config: Mapping[str, Any]) -> None:
    if config["llm"]["provider_mode"] == "custom" and not config["llm"]["provider_ids"]:
        raise ConfigurationError("指定模型时至少选择一个模型")
    if (
        config["llm"]["persona_mode"] == "custom"
        and not config["llm"]["persona_id"].strip()
    ):
        raise ConfigurationError("指定人格时必须选择人格")
    if config["llm"]["call_timeout_seconds"] > config["llm"]["total_timeout_seconds"]:
        raise ConfigurationError("单次调用超时不能大于总时限")
    system = config["llm_replies"]["system_prompt"]
    try:
        fields = {
            field for _, field, _, _ in _FORMATTER.parse(system) if field is not None
        }
    except ValueError as exc:
        raise ConfigurationError(
            "llm_replies.system_prompt 的大括号不匹配；输出字面大括号请写 {{ 或 }}"
        ) from exc
    if fields - {"max_chars"}:
        raise ConfigurationError(
            "llm_replies.system_prompt 只能使用变量 {max_chars}；输出字面大括号请写 {{ 或 }}"
        )


def _validate_sentiment(config: Mapping[str, Any]) -> None:
    current = config["sentiment"]
    if current["batch_max_messages"] > current["buffer_max_messages"]:
        raise ConfigurationError("每批条数不能大于单群缓冲上限")
    if current["buffer_max_messages"] > current["global_buffer_max_messages"]:
        raise ConfigurationError("单群缓冲上限不能大于全部群合计上限")


def validate_keywords(keywords: Mapping[str, Any]) -> None:
    """拒绝格式危险或跨动作完全冲突的命令别名。"""

    if set(keywords) != set(ACTIONS):
        raise ConfigurationError("commands.keywords 必须包含全部动作且不能包含未知动作")
    seen: dict[str, str] = {}
    for action in ACTIONS:
        values = keywords[action]
        if not isinstance(values, list) or not 1 <= len(values) <= 20:
            raise ConfigurationError(f"commands.keywords.{action} 必须有 1～20 个别名")
        cleaned: set[str] = set()
        for keyword in values:
            if not isinstance(keyword, str):
                raise ConfigurationError(f"commands.keywords.{action} 别名必须是文本")
            normalized = keyword.strip()
            if (
                normalized != keyword
                or not 1 <= len(keyword) <= 32
                or "\n" in keyword
                or "\r" in keyword
            ):
                raise ConfigurationError(
                    f"commands.keywords.{action} 别名必须为 1～32 字符且无首尾空格/换行"
                )
            if keyword.startswith("#") or keyword.isdecimal():
                raise ConfigurationError(
                    f"命令别名不能与角色ID或邀请编号文法冲突：{keyword}"
                )
            if keyword in cleaned:
                continue
            cleaned.add(keyword)
            previous = seen.get(keyword)
            if previous and previous != action:
                raise ConfigurationError(
                    f"命令别名“{keyword}”同时指向 {previous} 和 {action}"
                )
            seen[keyword] = action


def _check_shape(value: Any, template: Any, path: str) -> None:
    if isinstance(template, dict):
        if not isinstance(value, Mapping) or set(value) != set(template):
            raise ConfigurationError(f"{path} 的字段结构不完整或包含未知字段")
        for key, child in template.items():
            _check_shape(value[key], child, f"{path}.{key}")
    elif isinstance(template, bool):
        _expect(isinstance(value, bool), path)
    elif isinstance(template, int):
        _expect(isinstance(value, int) and not isinstance(value, bool), path)
    elif isinstance(template, float):
        _expect(isinstance(value, (int, float)) and not isinstance(value, bool), path)
    elif isinstance(template, list):
        _expect(isinstance(value, list), path)
    elif template is not None:
        _expect(isinstance(value, type(template)), path)


def _expect(condition: bool, path: str) -> None:
    if not condition:
        raise ConfigurationError(f"配置字段类型错误：{path}")
