"""角色目录的统一入库管线：图片校验落盘、角色写入、卡池关联。

内置种子、角色包导入、仓库同步、批量传图和手动编辑都从这里写库；
各入口只负责解析来源、预览差异，并选择冲突、图片与卡池策略。
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from io import BytesIO
from pathlib import Path
from sqlite3 import Connection
from typing import Any, Literal

from PIL import Image, UnidentifiedImageError

from ...models.errors import StorageError

_IMAGE_FORMATS = {
    "PNG": ("png", "image/png"),
    "JPEG": ("jpg", "image/jpeg"),
    "WEBP": ("webp", "image/webp"),
}
# 仓库与内置清单里随角色保存的来源说明。
PROVENANCE_KEYS = (
    "game",
    "gender_basis",
    "source_role_ids",
    "release_status",
    "material_status",
    "source_url",
    "verified_on",
)


@dataclass(frozen=True, slots=True)
class MediaItem:
    """已校验的图片；``load`` 延迟读取内容，只有需要落盘时才调用。"""

    digest: str
    extension: str
    mime_type: str
    byte_size: int
    width: int
    height: int
    load: Callable[[], bytes]
    source_url: str | None = None


@dataclass(frozen=True, slots=True)
class CharacterEntry:
    """一个待写入的角色。``pool_ids`` 为 None 时不改动现有卡池归属。"""

    id: str
    name: str
    gender: str
    enabled: bool
    aliases: Sequence[str] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)
    image_hashes: Sequence[str] = ()
    pool_ids: Sequence[str] | None = None


@dataclass(frozen=True, slots=True)
class CharacterResult:
    revision: int
    created: bool
    image_hashes: tuple[str, ...]
    joined_pools: tuple[str, ...]
    removed_pools: tuple[str, ...]
    unresolved_pools: tuple[str, ...]


# --- 图片 ---


def inspect_image(payload: bytes, max_pixels: int) -> tuple[int, int, str, str]:
    """返回（宽, 高, 扩展名, MIME）；格式、像素或内容不合格时抛 StorageError。"""

    try:
        with Image.open(BytesIO(payload)) as image:
            width, height = image.size
            image_format = image.format
            if width < 1 or height < 1 or width * height > max_pixels:
                raise StorageError("图片像素数超过配置上限。")
            image.verify()
        if image_format not in _IMAGE_FORMATS:
            raise StorageError("只接受 PNG、JPEG 或 WebP 图片。")
        extension, mime_type = _IMAGE_FORMATS[image_format]
        return width, height, extension, mime_type
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as exc:
        raise StorageError(f"图片解码失败：{exc}") from exc


def inspect_uploaded_image(
    payload: bytes, max_pixels: int
) -> tuple[int, int, str, str]:
    """校验管理员上传的图片；格式或内容问题是输入错误，转为可直接展示的说明。"""

    try:
        return inspect_image(payload, max_pixels)
    except StorageError as exc:
        message = str(exc)
        if message.startswith("图片解码失败"):
            message = "无法读取图片内容：文件可能已损坏，或不是 PNG、JPEG、WebP 图片。"
        elif message.startswith("只接受"):
            message = "只接受 PNG、JPEG 或 WebP 图片，请转换格式后再上传。"
        elif message.startswith("图片像素数"):
            message = "图片分辨率过大，请缩小后再上传。"
        raise ValueError(message) from exc


def write_content(target: Path, payload: bytes) -> None:
    """原子写入按内容寻址的文件；目标已存在时不重写。"""

    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        return
    file_descriptor, temporary_name = tempfile.mkstemp(
        prefix=".media-", dir=target.parent
    )
    try:
        with os.fdopen(file_descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary_name, target)
        except FileExistsError:
            pass
        except OSError:
            if not target.exists():
                os.replace(temporary_name, target)
                temporary_name = ""
    finally:
        if temporary_name and os.path.exists(temporary_name):
            os.unlink(temporary_name)


def store_media(db: Connection, media_root: Path, item: MediaItem, now: int) -> None:
    """把图片写入媒体目录并登记；已登记且文件完好时不改动原记录。"""

    row = db.execute(
        "SELECT relative_path FROM media_blobs WHERE hash=?", (item.digest,)
    ).fetchone()
    if row and _content_matches(media_root / row["relative_path"], item):
        return
    relative = Path("sha256") / f"{item.digest}.{item.extension}"
    target = media_root / relative
    if not _content_matches(target, item):
        payload = item.load()
        if hashlib.sha256(payload).hexdigest() != item.digest:
            raise StorageError("图片内容与登记的 SHA-256 不一致，请重新上传或预检。")
        target.unlink(missing_ok=True)
        write_content(target, payload)
    db.execute(
        """INSERT INTO media_blobs(hash,relative_path,mime_type,byte_size,width,height,source_url,verified_at)
           VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(hash) DO UPDATE SET relative_path=excluded.relative_path,
           mime_type=excluded.mime_type,byte_size=excluded.byte_size,width=excluded.width,height=excluded.height,
           source_url=COALESCE(excluded.source_url,media_blobs.source_url),verified_at=excluded.verified_at""",
        (
            item.digest,
            # 始终用正斜杠，数据目录才能在 Windows 与 Linux 之间搬动。
            relative.as_posix(),
            item.mime_type,
            item.byte_size,
            item.width,
            item.height,
            item.source_url,
            now,
        ),
    )


def _content_matches(path: Path, item: MediaItem) -> bool:
    try:
        if path.stat().st_size != item.byte_size:
            return False
        return hashlib.sha256(path.read_bytes()).hexdigest() == item.digest
    except OSError:
        return False


# --- 角色与卡池 ---


def pool_accepts(mode: str, gender: str) -> bool:
    """老婆池收女性，老公池收男性；未指定性别的角色两边都可以。"""

    return gender == "unspecified" or (mode == "wife") == (gender == "female")


def write_character(
    db: Connection,
    entry: CharacterEntry,
    *,
    expected_revision: int,
    images: Literal["replace", "append"] = "replace",
    pools: Literal["strict", "match"] = "strict",
) -> CharacterResult:
    """按修订号写入角色、图片与卡池归属。

    ``pools="strict"`` 时任一卡池不可用就整体失败；``"match"`` 时加入可用的卡池，
    其余列入 ``unresolved_pools``。两种方式都会移出未列出的卡池。
    """

    row = db.execute(
        "SELECT revision,deleted_at,provenance_json FROM characters WHERE id=?",
        (entry.id,),
    ).fetchone()
    current = int(row["revision"]) if row else 0
    if row and row["deleted_at"] is not None:
        raise StorageError("已删除角色不能直接复用 ID。")
    if current != expected_revision:
        raise StorageError(f"角色版本冲突：预期 {expected_revision}，当前 {current}。")
    wanted_pools, unresolved = _usable_pools(db, entry.pool_ids or (), entry.gender)
    if unresolved and pools == "strict":
        raise ValueError("角色池不存在、已删除或与角色性别不匹配。")
    hashes = list(dict.fromkeys(entry.image_hashes))
    if images == "append":
        stored = [
            str(image[0])
            for image in db.execute(
                "SELECT media_hash FROM character_images WHERE character_id=? ORDER BY ordinal,media_hash",
                (entry.id,),
            )
        ]
        hashes = list(dict.fromkeys([*stored, *hashes]))
    if any(
        db.execute("SELECT 1 FROM media_blobs WHERE hash=?", (digest,)).fetchone()
        is None
        for digest in hashes
    ):
        raise ValueError("角色引用了尚未上传的图片素材。")
    provenance = json.loads(row["provenance_json"]) if row else {}
    provenance.update(entry.provenance)
    revision = current + 1
    db.execute(
        """INSERT INTO characters(id,name,aliases_json,gender,enabled,revision,provenance_json)
           VALUES(?,?,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET name=excluded.name,aliases_json=excluded.aliases_json,
           gender=excluded.gender,enabled=excluded.enabled,revision=excluded.revision,provenance_json=excluded.provenance_json""",
        (
            entry.id,
            entry.name,
            json.dumps(list(entry.aliases), ensure_ascii=False),
            entry.gender,
            int(entry.enabled),
            revision,
            json.dumps(provenance, ensure_ascii=False),
        ),
    )
    db.execute("DELETE FROM character_images WHERE character_id=?", (entry.id,))
    db.executemany(
        "INSERT INTO character_images(character_id,media_hash,ordinal) VALUES(?,?,?)",
        [(entry.id, digest, ordinal) for ordinal, digest in enumerate(hashes)],
    )
    removed: list[str] = []
    if entry.pool_ids is not None:
        before = [
            str(pool[0])
            for pool in db.execute(
                "SELECT pool_id FROM pool_members WHERE character_id=?", (entry.id,)
            )
        ]
        removed = [pool_id for pool_id in before if pool_id not in wanted_pools]
        db.executemany(
            "DELETE FROM pool_members WHERE pool_id=? AND character_id=?",
            [(pool_id, entry.id) for pool_id in removed],
        )
        _join_pools(db, entry.id, wanted_pools)
    return CharacterResult(
        revision=revision,
        created=row is None,
        image_hashes=tuple(hashes),
        joined_pools=tuple(wanted_pools),
        removed_pools=tuple(removed),
        unresolved_pools=tuple(unresolved),
    )


def seed_character(db: Connection, entry: CharacterEntry) -> bool:
    """只在角色不存在时插入；已有角色（含已删除的）属于管理员，绝不覆盖。"""

    result = db.execute(
        """INSERT OR IGNORE INTO characters(id,name,aliases_json,gender,enabled,revision,provenance_json)
           VALUES(?,?,?,?,?,1,?)""",
        (
            entry.id,
            entry.name,
            json.dumps(list(entry.aliases), ensure_ascii=False),
            entry.gender,
            int(entry.enabled),
            json.dumps(dict(entry.provenance), ensure_ascii=False),
        ),
    )
    return result.rowcount > 0


def seed_pool(
    db: Connection, pool_id: str, name: str, mode: str, *, builtin: bool
) -> bool:
    """只在角色池不存在时插入。"""

    result = db.execute(
        "INSERT OR IGNORE INTO pools(id,name,mode,builtin,revision) VALUES(?,?,?,?,1)",
        (pool_id, name, mode, int(builtin)),
    )
    return result.rowcount > 0


def join_matching_pools(
    db: Connection, character_id: str, gender: str, pool_ids: Sequence[str]
) -> None:
    """加入存在且性别匹配的卡池，其余忽略；不移出任何卡池。"""

    _join_pools(db, character_id, _usable_pools(db, pool_ids, gender)[0])


def write_pool(
    db: Connection,
    pool_id: str,
    name: str,
    mode: str,
    character_ids: Sequence[str],
    *,
    expected_revision: int,
    builtin: bool = False,
) -> int:
    """按修订号写入角色池并整体替换成员，返回新修订号。``builtin`` 只影响新建。"""

    row = db.execute(
        "SELECT revision,deleted_at FROM pools WHERE id=?", (pool_id,)
    ).fetchone()
    current = int(row["revision"]) if row else 0
    if row and row["deleted_at"] is not None:
        raise StorageError("已删除角色池不能直接复用 ID。")
    if current != expected_revision:
        raise StorageError(
            f"角色池版本冲突：预期 {expected_revision}，当前 {current}。"
        )
    for character_id in character_ids:
        character = db.execute(
            "SELECT gender,deleted_at FROM characters WHERE id=?", (character_id,)
        ).fetchone()
        if (
            character is None
            or character["deleted_at"] is not None
            or not pool_accepts(mode, character["gender"])
        ):
            raise ValueError("角色池包含不存在、已删除或性别不匹配的角色。")
    revision = current + 1
    db.execute(
        """INSERT INTO pools(id,name,mode,builtin,revision) VALUES(?,?,?,?,?)
           ON CONFLICT(id) DO UPDATE SET name=excluded.name,mode=excluded.mode,revision=excluded.revision""",
        (pool_id, name, mode, int(builtin), revision),
    )
    db.execute("DELETE FROM pool_members WHERE pool_id=?", (pool_id,))
    db.executemany(
        "INSERT INTO pool_members(pool_id,character_id) VALUES(?,?)",
        [(pool_id, character_id) for character_id in character_ids],
    )
    return revision


def _join_pools(db: Connection, character_id: str, pool_ids: Sequence[str]) -> None:
    db.executemany(
        "INSERT OR IGNORE INTO pool_members(pool_id,character_id) VALUES(?,?)",
        [(pool_id, character_id) for pool_id in pool_ids],
    )


def _usable_pools(
    db: Connection, pool_ids: Sequence[str], gender: str
) -> tuple[list[str], list[str]]:
    usable: list[str] = []
    unresolved: list[str] = []
    for pool_id in dict.fromkeys(pool_ids):
        row = db.execute(
            "SELECT mode FROM pools WHERE id=? AND deleted_at IS NULL", (pool_id,)
        ).fetchone()
        accepted = row is not None and pool_accepts(row["mode"], gender)
        (usable if accepted else unresolved).append(pool_id)
    return usable, unresolved


# --- 同步基线 ---


def catalog_source_json(item: Mapping[str, Any]) -> str:
    """仓库条目的规范文本；``pool_ids`` 是本地推导字段，不参与比较。"""

    return json.dumps(
        {key: value for key, value in item.items() if key != "pool_ids"},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def write_baseline(
    db: Connection,
    kind: str,
    item: Mapping[str, Any],
    commit_sha: str,
    now: int,
    *,
    overwrite: bool,
) -> None:
    """记录本地内容对应的仓库版本，供下次同步判断“仅仓库有更新”还是冲突。"""

    source = catalog_source_json(item)
    conflict = (
        """DO UPDATE SET source_json=excluded.source_json,source_sha=excluded.source_sha,
           commit_sha=excluded.commit_sha,updated_at=excluded.updated_at"""
        if overwrite
        else "DO NOTHING"
    )
    db.execute(
        f"""INSERT INTO catalog_sync_baselines(entity_kind,entity_id,source_json,source_sha,commit_sha,updated_at)
            VALUES(?,?,?,?,?,?) ON CONFLICT(entity_kind,entity_id) {conflict}""",
        (
            kind,
            item["id"],
            source,
            hashlib.sha256(source.encode()).hexdigest(),
            commit_sha,
            now,
        ),
    )
