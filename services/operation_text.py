"""把操作记录写成一句中文：谁、对谁、做了什么、结果如何。管理页与查询工具共用。"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from sqlite3 import Connection
from typing import Any

KIND_LABELS = {
    "draw": "抽取",
    "draw_designated": "指定",
    "steal": "抢夺",
    "force": "强娶",
    "gift": "赠送",
    "gift_accept": "接受赠送",
    "gift_reject": "拒绝赠送",
    "gift_cancel": "取消赠送",
    "divorce": "离婚",
    "set_wife": "管理员设置老婆",
    "command_cooldown": "指令冷却",
    "member_reconcile": "成员退群",
    "sentiment_adjust": "AI 好感度评估",
    "relationship_end": "后台：结束关系",
    "intimacy_set": "后台：修改亲密度",
    "activity_set": "后台：修改活跃度",
    "counter_reset": "后台：清零计数",
    "period_reset_relations": "后台：重置关系",
    "period_reset_counters": "后台：重置每日数据",
}

# 结果码 →（说明, 是否成功）。成功指业务上达成了目的。
RESULT_LABELS: dict[str, tuple[str, bool]] = {
    "DRAWN": ("成功", True),
    "DESIGNATED_DRAWN": ("成功", True),
    "STOLEN": ("成功", True),
    "FORCED": ("成功", True),
    "GIFTED": ("已送出", True),
    "GIFT_ACCEPTED": ("已接受", True),
    "INVITE_CREATED": ("等待对方确认", True),
    "INVITE_REJECTED": ("已拒绝", True),
    "INVITE_CANCELLED": ("已取消", True),
    "DIVORCED": ("已解除", True),
    "MEMBER_REMOVED": ("关系已结束，返还一次抽取", True),
    "ADMIN_APPLIED": ("已执行", True),
    "APPLIED": ("已计分", True),
    "EMPTY": ("没有可计分的对话", True),
    "VOID": ("作废：模型超时、限流或输出无法解析", False),
    "ALREADY_HELD": ("已经持有", True),
    "ALREADY_HOLDS": ("对方已经是自己的", False),
    "STEAL_FAILED": ("失败", False),
    "FORCE_FAILED": ("失败", False),
    "CAPACITY_FULL": ("持有名额已满", False),
    "NO_DRAW_QUOTA": ("普通抽取次数用完", False),
    "NO_DESIGNATED_QUOTA": ("指定次数用完", False),
    "NO_CANDIDATE": ("没有可抽取的对象", False),
    "STEAL_LIMIT": ("抢夺次数用完", False),
    "STEAL_COOLDOWN": ("抢夺冷却中", False),
    "FORCE_LIMIT": ("强娶次数用完", False),
    "DIVORCE_LIMIT": ("离婚次数用完", False),
    "TARGET_PROTECTED": ("对方被抢次数已满", False),
    "STEAL_SLOT_LOCKED": ("对方的关系受保护", False),
    "STEAL_OWN_PARTNER": ("对方的群友就是自己", False),
    "RELATIONSHIP_LOCKED": ("自己的关系受保护", False),
    "RELATIONSHIP_NOT_FOUND": ("没有这段关系", False),
    "NO_TARGET_RELATIONSHIP": ("对方没有可抢的关系", False),
    "RECIPIENT_FULL": ("对方名额已满", False),
    "RECIPIENT_HOLDS": ("对方已持有", False),
    "GIFT_TO_SUBJECT": ("不能把群友送给本人", False),
    "FORCE_TARGET_TAKEN": ("对方刚被别人娶走", False),
    "DESIGNATED_OCCUPIED": ("角色已被持有", False),
    "DESIGNATED_DISABLED": ("指定已关闭", False),
    "MODE_DISABLED": ("玩法已关闭", False),
    "INVALID_TARGET": ("目标无效", False),
    "INVITE_INVALID": ("邀请无效", False),
    "INVITE_EXPIRED": ("邀请已过期", False),
    "INVITE_INVALIDATED": ("邀请已失效", False),
    "INVITE_NOT_OWNED": ("不是自己的邀请", False),
    "INVITE_ALREADY_PENDING": ("已有待处理邀请", False),
    "INVITE_LIMIT": ("待处理邀请过多", False),
    "INVALID_PROBABILITY": ("成功率配置无效", False),
    "INVALID_TIMEOUT": ("超时配置无效", False),
    "COMMAND_COOLDOWN": ("指令冷却中", False),
}

_ROLE = {"wife": "老婆", "husband": "老公", "member": "群友"}


def result_label(code: str) -> str:
    return RESULT_LABELS.get(code, (code, False))[0]


def succeeded(code: str) -> bool:
    return RESULT_LABELS.get(code, ("", False))[1]


def describe_operations(
    db: Connection, scope_id: int, rows: Iterable[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """补上成员名称与关系对象。只读取这些记录涉及的成员与关系。"""

    items = []
    for row in rows:
        item = dict(row)
        item["data"] = json.loads(item.pop("data_json"))
        items.append(item)
    relations = _relations(db, {_relation_id(item["data"]) for item in items})
    people: set[str] = set()
    for item in items:
        relation = relations.get(_relation_id(item["data"]))
        item["_relation"] = relation
        item["target_id"] = _target_id(item, relation)
        if item["actor_type"] == "qq":
            people.add(str(item["actor_id"]))
        if item["target_id"]:
            people.add(item["target_id"])
    names = member_names(db, scope_id, people)
    for item in items:
        relation = item.pop("_relation")
        code = str(item["result_code"])
        item["kind_label"] = KIND_LABELS.get(item["kind"], item["kind"])
        item["result_label"] = result_label(code)
        item["success"] = succeeded(code)
        item["actor_name"] = (
            names.get(str(item["actor_id"]), str(item["actor_id"]))
            if item["actor_type"] == "qq"
            else ("管理员 " + str(item["actor_id"]))
            if item["actor_type"] == "dashboard"
            else "系统"
        )
        target = item["target_id"]
        item["target_name"] = names.get(target, target) if target else ""
        item["object_name"] = _object_name(item["data"], relation)
        item["text"] = _sentence(item)
    return items


def member_names(db: Connection, scope_id: int, ids: Iterable[str]) -> dict[str, str]:
    wanted = sorted({item for item in ids if item})
    if not wanted:
        return {}
    return {
        str(row["user_id"]): str(row["card"] or row["nickname"] or row["user_id"])
        for row in db.execute(
            "SELECT user_id,card,nickname FROM members WHERE scope_id=? AND user_id IN (SELECT value FROM json_each(?))",
            (scope_id, json.dumps(wanted)),
        )
    }


def _relation_id(data: Mapping[str, Any]) -> str:
    return str(data.get("new_relationship_id") or data.get("relationship_id") or "")


def _relations(db: Connection, ids: set[str]) -> dict[str, dict[str, Any]]:
    wanted = sorted(ids - {""})
    if not wanted:
        return {}
    return {
        str(row["id"]): dict(row)
        for row in db.execute(
            """SELECT r.id,r.owner_id,r.subject_kind,r.subject_id,r.source_owner_id,s.name
               FROM relationships r JOIN subject_snapshots s ON s.id=r.snapshot_id
               WHERE r.id IN (SELECT value FROM json_each(?))""",
            (json.dumps(wanted),),
        )
    }


def _target_id(item: Mapping[str, Any], relation: Mapping[str, Any] | None) -> str:
    """这次操作针对的群友；对象是角色时返回空。"""

    data, kind = item["data"], item["kind"]
    if data.get("recipient_id"):
        return str(data["recipient_id"])
    spec = data.get("spec") or {}
    if spec.get("user_id") or spec.get("source_id"):
        return str(spec.get("user_id") or spec["source_id"])
    if kind == "steal":
        # 成功与失败都记录了原持有者；更早的记录只能从关系里找。
        owner = data.get("old_owner_id") or (relation or {}).get("source_owner_id")
        return str(owner or "")
    if kind == "relationship_end":
        return str((data.get("before") or {}).get("owner_id") or "")
    if kind == "member_reconcile":
        return str(data.get("owner_id") or "")
    candidate = data.get("candidate") or {}
    if candidate.get("subject_kind") == "member":
        return str(candidate["subject_id"])
    if item["mode"] == "member" and data.get("subject_id"):
        return str(data["subject_id"])
    return ""


def _object_name(data: Mapping[str, Any], relation: Mapping[str, Any] | None) -> str:
    candidate = data.get("candidate") or {}
    name = candidate.get("name") or data.get("name") or (relation or {}).get("name")
    return str(name or "")


def _sentence(item: Mapping[str, Any]) -> str:
    """例如“小明 抢走了 小红 的老婆 今汐”。失败时写明原因。"""

    actor, target, subject = (
        item["actor_name"],
        item["target_name"],
        item["object_name"],
    )
    role, kind, code = (
        _ROLE.get(item["mode"] or "", ""),
        item["kind"],
        item["result_code"],
    )
    if kind == "command_cooldown":
        return f"{actor} 操作过快，指令冷却中"
    if kind == "sentiment_adjust":
        return f"AI 好感度评估：{item['result_label']}"
    if kind == "member_reconcile":
        return f"{subject or '群友'} 退群，{target} 的关系结束"
    if item["actor_type"] == "dashboard":
        return f"{actor} {item['kind_label'].removeprefix('后台：')}" + (
            f"：{target}" if target else ""
        )
    if code in {"DRAWN", "DESIGNATED_DRAWN", "FORCED"}:
        verb = {
            "draw": "抽到",
            "draw_designated": "指定了",
            "force": "强娶了",
            "set_wife": "设置了",
        }.get(kind, "得到")
        return f"{actor} {verb}{role} {subject or target}".rstrip()
    if code == "STOLEN":
        return f"{actor} 抢走了 {target or '别人'} 的{role} {subject}".rstrip()
    if code == "GIFTED":
        return f"{actor} 把{role} {subject} 送给了 {target}"
    if code == "DIVORCED":
        return f"{actor} 与{role} {subject or target} 解除了关系"
    if kind == "gift" and target:
        return f"{actor} 赠送{role}{f' {subject}' if subject else ''}给 {target}：{item['result_label']}"
    object_text = f" {subject or target}" if subject or target else ""
    return f"{actor} {item['kind_label']}{role}{object_text}：{item['result_label']}"
