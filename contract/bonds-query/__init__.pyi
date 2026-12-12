from typing import Any, Protocol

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
