"""回复文案的旧键映射与固定系统提示。

- 0.4.0 把同一句话按场景拆成的多条文案并成一条，场景差异用变量填入；业务代码
  仍按旧键渲染时，经 MESSAGE_ALIASES 改用合并后的条目并补上变量。
- 配置错误、未知结果等系统提示不开放配置，使用固定文字。
"""

from __future__ import annotations

# 合并后的条目 → 被并入的旧键与渲染时自动填的变量。
MERGES: dict[str, list[tuple[str, dict[str, str]]]] = {
    "errors.target_required": [
        ("errors.force_target_required", {}),
        ("errors.steal_target_required", {}),
        ("errors.gift_target_required", {}),
        ("errors.affection_target_required", {}),
    ],
    "errors.target_invalid": [
        ("errors.target_is_self", {"reason": "这是你自己"}),
        ("errors.target_is_bot", {"reason": "ta 是机器人"}),
        (
            "errors.target_ineligible",
            {
                "reason": "ta 暂时不能参与（可能被管理员排除、已退群，或插件还没记录到 ta）"
            },
        ),
        ("errors.target_opted_out", {"reason": "ta 没有参与娶群友"}),
        ("errors.target_refuses_force", {"reason": "ta 不接受强娶"}),
        ("results.steal_own_partner", {"reason": "ta 娶的就是你，不用抢"}),
        ("results.gift_to_subject", {"reason": "不能把 ta 送给 ta 本人"}),
        ("results.invalid_target", {"reason": "这个指令不能对 ta 使用"}),
    ],
    "errors.feature_disabled": [
        ("errors.mode_closed", {"feature": "这个玩法"}),
        ("errors.force_disabled", {"feature": "强娶"}),
        ("errors.steal_disabled", {"feature": "抢夺"}),
        ("errors.gift_disabled", {"feature": "赠送"}),
        ("errors.divorce_disabled", {"feature": "离婚"}),
        ("results.designated_disabled", {"feature": "指定抽取"}),
        ("results.mode_disabled", {"feature": "赠送"}),
        ("errors.rank_intimacy_disabled", {"feature": "亲密度排行"}),
        ("errors.rank_activity_disabled", {"feature": "活跃度排行"}),
        ("errors.rank_force_disabled", {"feature": "被强娶排行"}),
    ],
    "results.quota_used_up": [
        ("results.force_limit", {"action": "强娶"}),
        ("results.steal_limit", {"action": "抢夺"}),
        ("results.divorce_limit", {"action": "离婚"}),
        ("results.no_designated_quota", {"action": "指定"}),
    ],
    "results.capacity_full_single": [
        ("results.capacity_full_single_wife", {"role": "老婆"}),
        ("results.capacity_full_single_husband", {"role": "老公"}),
    ],
    "results.invite_invalid": [
        ("results.invite_expired", {}),
        ("results.invite_invalidated", {}),
        ("results.invite_invalid", {}),
    ],
    "errors.relation_ambiguous": [
        ("errors.steal_relation_ambiguous", {}),
        ("errors.gift_relation_ambiguous", {}),
        ("errors.divorce_ambiguous", {}),
    ],
    "errors.character_ambiguous": [
        ("errors.designated_ambiguous", {}),
        ("errors.character_info_ambiguous", {}),
        ("errors.admin_set_ambiguous", {}),
    ],
    "errors.relation_missing": [
        ("errors.steal_relation_missing", {}),
        ("errors.gift_relation_missing", {}),
    ],
    "errors.character_missing": [
        ("errors.designated_missing", {}),
        ("errors.character_info_missing", {}),
        ("errors.admin_set_missing", {}),
    ],
    "results.draw_character": [
        ("results.draw_wife", {"role": "老婆"}),
        ("results.draw_husband", {"role": "老公"}),
    ],
    "results.designated": [
        ("results.designated_wife", {"role": "老婆"}),
        ("results.designated_husband", {"role": "老公"}),
    ],
}

# 必须列出候选项的条目：合并来的文案没有 {candidates} 时补在末尾。

# 不再开放配置的系统提示，使用固定文字。
SYSTEM_MESSAGES: dict[str, str] = {
    "results.invalid_probability": "成功率配置无效，请联系管理员检查设置。",
    "results.invalid_timeout": "赠送超时配置无效，请联系管理员检查设置。",
    "results.unknown_result": "操作未完成：{code}",
    "errors.operation_error": "{detail}",
    "errors.syntax_error": "{detail}",
    "errors.paused": "正在维护数据，请几分钟后再试。",
    "errors.members_unavailable": "暂时读取不到群成员列表，请稍后再试。",
}

# 渲染时：旧 (分类, 键) → (合并后的分类, 键, 变量)。
MESSAGE_ALIASES: dict[tuple[str, str], tuple[str, str, dict[str, str]]] = {
    tuple(source.split(".", 1)): (*target.split(".", 1), values)  # type: ignore[misc]
    for target, sources in MERGES.items()
    for source, values in sources
    if source != target
}
# 结果码 RELATIONSHIP_LOCKED 在离婚中出现时（赠送由调用方改用 gift_locked）。
MESSAGE_ALIASES[("results", "relationship_locked")] = ("results", "divorce_locked", {})
