from typing import Any, Protocol

class CharacterCatalogService(Protocol):
    """查询角色目录与已下载到本地的角色图片。"""

    async def list_pools(self) -> list[dict[str, Any]]:
        """全部角色池：``id``、``name``、``mode``（wife/husband）、``character_count``。"""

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

    async def get_character(self, character_id: str) -> dict[str, Any] | None:
        """角色详情：``id/name/aliases/gender/pools/images``；不存在或已停用时返回 None。

        ``images`` 是本机图片的绝对路径，只读使用，请勿修改或删除这些文件。
        """
