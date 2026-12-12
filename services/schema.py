"""SQLite 结构迁移。

0.6.0 起以 0.5.x 的结构为基线（迁移 23）：新库执行 ``000_baseline.sql``；已有库
必须是 0.4.0～0.5.x 升级完成的完整 001～023 记录，更早的库请先用 0.5.1 打开升级。
之后的结构变更放在 ``024_*.sql`` 起的新文件里，按编号依次执行。
"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from astrbot.api import logger

from ..models.errors import StorageError
from .config_schema import ACTIONS, DEFAULT_KEYWORDS, shared_defaults
from .settings import merge_sparse, sparse_diff, validate_config

BASELINE_VERSION = 23
BASELINE_FILE = "000_baseline.sql"

# 0.4.0～0.5.x 执行过的迁移 001～023 的校验和（LF, CRLF）。迁移文件已删除，
# 只用于识别这些版本留下的数据库与备份。
LEGACY_CHAIN: tuple[tuple[str, str], ...] = (
    (
        "99c9e652e7a46b7b463aa3f87a783be9f98802e011cf8badc2fe301867e9e499",
        "6ba49ce6b736a45374acf15aca8c0ce68901260c05f85f3c7a0f705bcf18af73",
    ),  # 001_initial.sql
    (
        "3f770ae01ce47dc0bc4c9303d419efc094a0275964865916cf7ae0d20f18593a",
        "ae6272b8b89f57702995a50d3c96f9255206ddd94943eb9594e00cc46695f48e",
    ),  # 002_catalog_packs.sql
    (
        "3e4aa0890bf3d19648b90eb8d5960c4724f2a51db81c7c5e20e301e06e204465",
        "1cc86df2c7287619a101ac1df105a51006e88bd76159df94b32431d040c9690f",
    ),  # 003_web_request_dedup.sql
    (
        "da0b2eaeb1dac46876561fe1127f376949a0c3cb0df277045402c26006491ce2",
        "ca7b4746895fe54d703d4a7bd7bbf5eecd7ca3f8dac05afa8d3ab22184008f5c",
    ),  # 004_catalog_admin.sql
    (
        "1876927b00795af1fd06fb84965f5b2b2abcbb908199308f5fa3eda3109d258e",
        "3e48ef1580a1be55ab3e87f10d2bcadda434eb9ca93d5b5dd7b8bde03de0e481",
    ),  # 005_admin_correction_preflights.sql
    (
        "af5e79ad3e2b9175361841be7d42639560fd30802600f521548ab2b9a5182f65",
        "419a4975a96cc09197ee3b3feff9874d6da0493b4b5cce833cec60ba01603e5b",
    ),  # 006_period_resets.sql
    (
        "5a96054751cbb218f4ead71c5a685c77e2990bdb1c326683495f3713a1670b12",
        "5404eaf1c8dfdacc6790419388bc8908dd996e930008b8e6360fefc58071a331",
    ),  # 007_steal_slots.sql
    (
        "fe0edd0146cbf2bf9bb27eed84a810ba8e94d186b2ebe82709183d9d70e4dd52",
        "4f87c5204d45a8b4dec34d3e2bb033cf94afdaed485c0ec1f4aad63376ca3d92",
    ),  # 008_catalog_sync.sql
    (
        "2dd9860207fcbbb4a2c8125e71a8ec9788f6eb2a6beff4a9e2889323fb2f0521",
        "8bea8a61904fad71d451d04a34cc31a944ffa3a635e24f25bb4ebb323f6dc266",
    ),  # 009_admin_set_wife.sql
    (
        "f2cda9dd550c2395722befb14d808555d1e2f2e2b42709d15770065f1b2ae17e",
        "42df3476cc91d87e893a9c6b7a142ccd3e0cf266655e7cd473c502202962dde3",
    ),  # 010_designated_slots.sql
    (
        "bea912981c68fffc7c18e220f0b941441a2a390b606418e4ae27f0c5afeed4c6",
        "40b56a0ef8951bebdafa990ebc9f5dc5dfdf8466730f3f0a09ee49f831336de5",
    ),  # 011_activity_days.sql
    (
        "a939983fc85a3e652fe573ef935e5b342204724174290ad22409ace8f1ec24a7",
        "c3c52f7930075b1d15f55f593d0959fbf827294f852c305ba7260d211b5796de",
    ),  # 012_message_templates.sql
    (
        "559167441d5bef212e174ecd7a361b3a4085f14f6402c73a3a79632e1c5bbf4c",
        "66bd8677dbf2d75829824ca43721f2d6a22e1476dd33e882fdcf687867ed1f63",
    ),  # 013_relationship_sources.sql
    (
        "2244291dd5bb5a8104bc47e2fae85a39f67048128b81b60ea7d661679f31be44",
        "c5483bb49d70e9c2677fdd3a52a9bd4a6f9ef79bced3885c86688954e96fc71e",
    ),  # 014_v2_settings_collection.sql
    (
        "cd96c0ab3d57d2c253bff0bf422498609998a202b6cc5668e52009cf329b7900",
        "f17c83c6f7bdc032b4b838af253ee74a91278db7725c8ff56e726605ecb2a234",
    ),  # 015_split_intimacy_rank.sql
    (
        "1efd127dfa98804dd423824d398e1e9a0e5b754120185ff8628bfaa478e868ef",
        "12c60556dad851962ed32650746e1adf73964e3f106780b6e823f593881f164f",
    ),  # 016_cleanup_and_decay.sql
    (
        "333d409c4affd24148b62177b7974b838d8155ef60b6bdbfabc2380031e36b93",
        "35065393f08f9a9e346c80fa28295d9bbc92bf558bd10e992d0a19eae9986e85",
    ),  # 017_remove_redraw_credits.sql
    (
        "8703b345a10f63cfcd56d011c70314929aad467e31317ee679bebebe95bd1b40",
        "fc0cc06ef8ff829a41e6bc841877ab3f628fb2017e5589b61991faf70258e41a",
    ),  # 018_sentiment_daily.sql
    (
        "09c167a19c137cc86524f60cd6fc906cf8d1c59770020e8752e546ea00df183e",
        "f9399b9ac1263d665554530aec839c511b88b27e5035fe076259a64393a75acf",
    ),  # 019_scope_identity.sql
    (
        "eef08f3f35e6136af246f434ee3fb83e38881c32fff4fa6d0e2d4e85aaddd5a7",
        "c6efbc954aa297694dba9b96f79fb21349a375ba0f07331fa18f94390e2551b5",
    ),  # 020_refresh_defaults.sql
    (
        "ee00566b8f8b65fececd63665d02bb933ffe0c4fba9b11f9521fe8576678b371",
        "c98a64645f05837ccb33a66d5823de6c3090a1c7de6ce8e55ac1c1f352782355",
    ),  # 021_refresh_defaults.sql
    (
        "b0335846230d8aa252b22f8c0c1a4a01f63d88754e3903ecab1839d5ac525573",
        "84deb926791ccefb2be35eb7f27a8bd2fc4ec39935282e36df36b92a210e82c9",
    ),  # 022_message_merge.sql
    (
        "e74b7f4899440fa190095ad03d04b31ce5dccc4acba8c7f2142cb2fb5c20e08f",
        "7c1bc5b55aa7fe218b65370fdcd3818386dde9f394ca0e714d73aa01760bb1dc",
    ),  # 023_quote_default.sql
)


def _sparse_global_settings(connection: sqlite3.Connection, _from_version: int) -> None:
    """迁移 024：全局配置改为只存与默认不同的部分，修订号不变。"""

    row = connection.execute(
        "SELECT value_json FROM settings WHERE scope_key='global'"
    ).fetchone()
    if row is None:
        return
    # 不在这里校验：群名单的旧格式由迁移 025 转换后再统一校验。
    full = merge_sparse(shared_defaults(), json.loads(row[0]))
    connection.execute(
        "UPDATE settings SET value_json=? WHERE scope_key='global'",
        (
            json.dumps(
                sparse_diff(shared_defaults(), full),
                ensure_ascii=False,
                allow_nan=False,
            ),
        ),
    )


def _structured_group_list(connection: sqlite3.Connection, from_version: int) -> None:
    """迁移 025：群名单从 JSON 三元组字符串改为 {self_id, group_id}。

    无法识别的条目（例如只写了群号）在 0.5.x 本来就不生效；不猜测机器人号，
    从名单移除并写进升级报告，提醒管理员重新添加。
    """

    row = connection.execute(
        "SELECT value_json FROM settings WHERE scope_key='global'"
    ).fetchone()
    if row is None:
        return
    value = json.loads(row[0])
    groups = value.get("access", {}).get("groups", {})
    entries = groups.get("ids")
    if not isinstance(entries, list):
        return
    converted: list[dict[str, str]] = []
    dropped: list[str] = []
    for entry in entries:
        try:
            triple = json.loads(entry) if isinstance(entry, str) else None
        except ValueError:
            triple = None
        if (
            isinstance(triple, list)
            and len(triple) == 3
            and all(str(part).isdecimal() for part in triple[1:])
        ):
            item = {"self_id": str(triple[1]), "group_id": str(triple[2])}
            if item not in converted:
                converted.append(item)
        else:
            dropped.append(str(entry))
    groups["ids"] = converted
    validate_config(merge_sparse(shared_defaults(), value))
    connection.execute(
        "UPDATE settings SET value_json=? WHERE scope_key='global'",
        (json.dumps(value, ensure_ascii=False, allow_nan=False),),
    )
    if not dropped:
        return
    notes = [
        f"群名单条目“{entry}”无法识别（缺少机器人号），在旧版本中也不生效，"
        "已从名单移除；请在管理页按“机器人号/群号”重新添加。"
        for entry in dropped
    ]
    logger.warning("今日姻缘：%s", "；".join(notes))
    connection.execute(
        "INSERT INTO migration_reports(id,source,from_version,to_version,report_json,created_at) VALUES(?,?,?,?,?,unixepoch())",
        (
            str(uuid.uuid4()),
            "database",
            from_version,
            25,
            json.dumps({"settings": {"global": notes}}, ensure_ascii=False),
        ),
    )


_NEW_ACTIONS = ("character_list", "group_rules", "my_settings")


def _keep_custom_keywords(connection: sqlite3.Connection, _from_version: int) -> None:
    """迁移 029：新增指令的默认关键词与管理员已设置的关键词相同时，让出重复的词。

    关键词跨指令重复会使整份配置无法通过校验，所以为新指令写入不冲突的关键词。
    """

    for key, text in connection.execute(
        "SELECT scope_key,value_json FROM settings"
    ).fetchall():
        value = json.loads(text)
        custom = value.get("commands", {}).get("keywords", {})
        used = {
            word
            for action, words in custom.items()
            if action in ACTIONS
            for word in words
        }
        changed = False
        for action in _NEW_ACTIONS:
            words = DEFAULT_KEYWORDS[action]
            if action in custom or not used.intersection(words):
                continue
            free = [word for word in words if word not in used]
            spare = f"查看{words[0]}"
            custom[action] = free or [spare]
            changed = True
        if changed:
            connection.execute(
                "UPDATE settings SET value_json=? WHERE scope_key=?",
                (json.dumps(value, ensure_ascii=False, allow_nan=False), key),
            )


# 需要在 SQL 之后、同一事务内执行的 Python 数据迁移：{版本: 函数(连接, 原版本)}。
HOOKS: Mapping[int, Callable[[sqlite3.Connection, int], None]] = {
    24: _sparse_global_settings,
    25: _structured_group_list,
    29: _keep_custom_keywords,
}
# 需要重建被引用的父表、必须在事务外关闭外键检查的迁移版本。
REBUILDS: frozenset[int] = frozenset()

TOO_OLD = (
    "数据库停留在迁移 {version}（0.4.0 之前的版本），本版本只支持从 0.5.x 升级。"
    "请先安装 0.5.1 启动一次完成升级，再更新到本版本；原数据库未改动。"
)


def checksum_variants(path: Path) -> tuple[str, str]:
    """迁移文件按 LF 与 CRLF 两种换行计算的校验和。

    Windows 检出可能把换行改成 CRLF；新库记录 LF 版本，校验时两种都接受。
    """

    data = path.read_bytes().replace(b"\r\n", b"\n")
    return (
        hashlib.sha256(data).hexdigest(),
        hashlib.sha256(data.replace(b"\n", b"\r\n")).hexdigest(),
    )


class Migrator:
    """读取迁移目录，校验已执行记录并把数据库升级到最新版本。"""

    def __init__(self, schema_path: Path) -> None:
        self.schema_path = schema_path
        self.baseline = schema_path / BASELINE_FILE
        self.files: dict[int, Path] = {}
        for path in sorted(schema_path.glob("[0-9][0-9][0-9]_*.sql")):
            version = int(path.name[:3])
            if version > BASELINE_VERSION:
                self.files[version] = path
        expected = list(
            range(BASELINE_VERSION + 1, BASELINE_VERSION + 1 + len(self.files))
        )
        if list(self.files) != expected:
            raise StorageError("迁移文件编号不连续。")
        self.latest = BASELINE_VERSION + len(self.files)

    def problem(self, applied: Mapping[int, str]) -> str | None:
        """已执行记录可以继续升级时返回 None，否则返回原因。"""

        if not applied:
            return "没有迁移记录。"
        current = max(applied)
        if current < BASELINE_VERSION:
            return TOO_OLD.format(version=current)
        if current > self.latest:
            return f"数据库版本 {current} 高于插件支持版本 {self.latest}。"
        if set(applied) == set(range(1, current + 1)):
            for version in range(1, BASELINE_VERSION + 1):
                if applied[version] not in LEGACY_CHAIN[version - 1]:
                    return f"数据库迁移 {version} 的校验和无效。"
        elif set(applied) == set(range(BASELINE_VERSION, current + 1)):
            if applied[BASELINE_VERSION] not in checksum_variants(self.baseline):
                return "数据库迁移基线的校验和无效。"
        else:
            return "数据库迁移记录不连续。"
        for version in range(BASELINE_VERSION + 1, current + 1):
            if applied[version] not in checksum_variants(self.files[version]):
                return f"数据库迁移 {version} 的校验和无效。"
        return None

    def accepts(self, applied: Sequence[Mapping[str, object]]) -> bool:
        """识别备份或导入文件里的迁移记录（``version`` 与 ``sha256``）。"""

        records = {int(item["version"]): str(item["sha256"]) for item in applied}  # type: ignore[call-overload]
        return len(records) == len(applied) and self.problem(records) is None

    def migrate(
        self, connection: sqlite3.Connection, backup: Callable[[int], None]
    ) -> None:
        """建立新库或升级已有库；升级前调用 ``backup(原版本)``。"""

        try:
            if not connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone():
                if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                ).fetchone():
                    raise StorageError("数据库已有数据表但没有迁移记录，无法识别。")
                checksum = checksum_variants(self.baseline)[0]
                connection.executescript(
                    "BEGIN IMMEDIATE;\n"
                    + self.baseline.read_text(encoding="utf-8")
                    + f"\nINSERT INTO schema_migrations(version,applied_at,checksum) VALUES({BASELINE_VERSION},unixepoch(),'{checksum}');\nCOMMIT;"
                )
                current = BASELINE_VERSION
            else:
                applied = {
                    int(row[0]): str(row[1])
                    for row in connection.execute(
                        "SELECT version,checksum FROM schema_migrations"
                    )
                }
                problem = self.problem(applied)
                if problem:
                    raise StorageError(problem)
                current = max(applied)
                if current < self.latest:
                    backup(current)
            for version in range(current + 1, self.latest + 1):
                self._apply(connection, version, current)
        except Exception as exc:
            if connection.in_transaction:
                connection.rollback()
            if isinstance(exc, StorageError):
                raise
            raise StorageError(f"SQLite 迁移失败：{exc}") from exc

    def _apply(
        self, connection: sqlite3.Connection, version: int, from_version: int
    ) -> None:
        path = self.files[version]
        checksum = checksum_variants(path)[0]
        rebuild = version in REBUILDS
        hook = HOOKS.get(version)
        if rebuild:
            # SQLite 重建被其他表引用的父表，外键开关必须在 BEGIN 之前设置。
            connection.execute("PRAGMA foreign_keys=OFF")
        try:
            connection.executescript(
                "BEGIN IMMEDIATE;\n"
                + path.read_text(encoding="utf-8")
                + f"\nINSERT INTO schema_migrations(version,applied_at,checksum) VALUES({version},unixepoch(),'{checksum}');"
            )
            if hook:
                hook(connection, from_version)
            if rebuild and connection.execute("PRAGMA foreign_key_check").fetchone():
                raise StorageError(f"迁移 {version} 的外键校验失败，已保留原数据。")
            connection.commit()
        finally:
            if connection.in_transaction:
                connection.rollback()
            if rebuild:
                connection.execute("PRAGMA foreign_keys=ON")
