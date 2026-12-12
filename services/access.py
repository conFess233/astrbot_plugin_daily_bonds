"""群级门禁、用户名单与机器人身份判定。"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..models.scope import Scope


def _same_group(entry: Mapping[str, str], scope: Scope) -> bool:
    """名单项按机器人号与群号匹配；平台适配器改名不影响已登记的群。"""

    return entry["self_id"] == scope.self_id and entry["group_id"] == scope.group_id


class AccessService:
    """统一执行宿主总开关之外的插件群/用户准入规则。"""

    @staticmethod
    def group_entry(scope: Scope) -> dict[str, str]:
        """群名单里标识一个群的条目。"""

        return {"self_id": scope.self_id, "group_id": scope.group_id}

    def group_allowed(self, config: Mapping[str, Any], scope: Scope) -> bool:
        if not config["enabled"]:
            return False
        groups = config["access"]["groups"]
        if groups["mode"] == "unrestricted":
            return True
        listed = any(_same_group(entry, scope) for entry in groups["ids"])
        return listed if groups["mode"] == "whitelist" else not listed

    @staticmethod
    def user_allowed(config: Mapping[str, Any], user_id: str) -> bool:
        users = config["access"]["users"]
        listed = user_id in users["ids"]
        if users["mode"] == "unrestricted":
            return True
        return listed if users["mode"] == "whitelist" else not listed

    @staticmethod
    def bot_ids(
        config: Mapping[str, Any], self_id: str, host_bot_ids: set[str] | None = None
    ) -> set[str]:
        return {self_id, *config["access"]["extra_bot_ids"], *(host_bot_ids or set())}
