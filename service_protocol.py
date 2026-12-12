"""本插件提供给其他插件的服务协议。

插件标识：``confess233/astrbot_plugin_daily_bonds``。全部为只读查询，需要 AstrBot 4.30.4 及以上。
群由 ``platform_id``（平台实例 ID）、``self_id``（机器人 QQ）、``group_id`` 三者共同确定。
"""

from typing import Any, Protocol

from astrbot.api.star import service_contract


@service_contract("bonds-query")
class BondsQueryService(Protocol):
    """查询群内当天的姻缘关系、亲密度与排行。群未启用时返回空结果，不抛异常。"""

    async def get_bonds(
        self, platform_id: str, self_id: str, group_id: str, user_id: str
    ) -> dict[str, Any]:
        """某人今天的关系。

        Returns:
            ``{"user_id", "name", "resets_at", "bonds": [...]}``，``resets_at`` 为 Unix 秒。
            每段关系含 ``mode``（wife/husband/member）、``name``、``subject_kind``
            （character/member）、``subject_id``（角色 ID 或 QQ 号）、``source``
            （draw/designated/steal/force/gift/admin）、``protected``、``streak``（连续天数）、
            ``mutual``（互相娶到）。没有数据时返回空字典。
        """
        ...

    async def get_intimacy(
        self,
        platform_id: str,
        self_id: str,
        group_id: str,
        source_id: str,
        target_id: str,
    ) -> dict[str, int]:
        """两位群友之间的亲密度。

        Returns:
            ``{"source_to_target": 分数, "target_to_source": 分数}``。没有数据时返回空字典。
        """
        ...

    async def get_ranking(
        self,
        platform_id: str,
        self_id: str,
        group_id: str,
        kind: str = "intimacy",
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        """本群排行，不含选择不上榜的人。

        Args:
            kind: ``intimacy``（单向亲密度）或 ``activity``（发言数）。
            limit: 返回条数，1 到 50。

        Returns:
            intimacy：``source_id/source_name/target_id/target_name/score``；
            activity：``user_id/name/messages/active_days``。排行关闭时为空列表。
        """
        ...


@service_contract("character-catalog")
class CharacterCatalogService(Protocol):
    """查询角色目录与已下载到本地的角色图片。"""

    async def list_pools(self) -> list[dict[str, Any]]:
        """全部角色池：``id``、``name``、``mode``（wife/husband）、``character_count``。"""
        ...

    async def search_characters(
        self, keyword: str, pool: str | None = None, limit: int = 20
    ) -> list[dict[str, Any]]:
        """按名称、别名或 ID 搜索启用的角色。

        Args:
            keyword: 关键词，空字符串表示全部。
            pool: 角色池 ID 或名称，省略表示不限。
            limit: 返回条数，1 到 100。

        Returns:
            每项含 ``id``、``name``、``aliases``、``gender``、``pool_ids``、``image_count``。
        """
        ...

    async def get_character(self, character_id: str) -> dict[str, Any] | None:
        """角色详情：``id/name/aliases/gender/pools/images``；不存在或已停用时返回 None。

        ``images`` 是本机图片的绝对路径，只读使用，请勿修改或删除这些文件。
        """
        ...
