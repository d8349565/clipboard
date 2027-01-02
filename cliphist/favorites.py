from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from threading import RLock

log = logging.getLogger(__name__)

from .models import ClipboardItem, content_fingerprint
from .settings import default_app_dir


# 收藏夹上限，超出后自动淘汰最旧的收藏，避免无限增长。
MAX_FAVORITES: int = 500


def item_fingerprint(item: ClipboardItem) -> str:
    return content_fingerprint(item)


def _encode_item(it: ClipboardItem, raw_ref: str | None, image_ref: str | None) -> dict:
    """编码收藏项。大的二进制负载通过 write_blob 写入独立文件，仅在 JSON 中保留摘要引用，避免 favorites.json 膨胀。"""
    return {
        "created_at": it.created_at.isoformat(),
        "item_type": it.item_type,
        "text": it.text,
        "file_paths": list(it.file_paths) if it.file_paths else None,
        "raw_blob": raw_ref,
        "image_blob": image_ref,
        "raw_size": it.raw_size or len(it.raw_bytes or b""),
        "image_size": it.image_size or len(it.image_bytes or b""),
    }


def _decode_item(data: dict, fav_id: str, blob_size) -> tuple[ClipboardItem, str | None, str | None] | None:
    try:
        created_at = datetime.fromisoformat(str(data.get("created_at") or ""))
        item_type = str(data.get("item_type") or "unknown")
        text = data.get("text")
        file_paths = data.get("file_paths")
        # 新格式：blob 摘要引用；旧格式：内联 base64，保持向后兼容。
        raw_ref = data.get("raw_blob")
        image_ref = data.get("image_blob")
        raw_ref = str(raw_ref) if raw_ref else None
        image_ref = str(image_ref) if image_ref else None
        if raw_ref:
            raw_bytes = None
            raw_size = int(data.get("raw_size") or blob_size(raw_ref))
        else:
            raw_b64 = data.get("raw_b64")
            raw_bytes = base64.b64decode(raw_b64) if raw_b64 else None
            raw_size = len(raw_bytes or b"")
        if image_ref:
            image_bytes = None
            image_size = int(data.get("image_size") or blob_size(image_ref))
        else:
            image_b64 = data.get("image_b64")
            image_bytes = base64.b64decode(image_b64) if image_b64 else None
            image_size = len(image_bytes or b"")
        fp = tuple(file_paths) if isinstance(file_paths, list) else None
        item = ClipboardItem(
            created_at=created_at,
            item_type=item_type,  # type: ignore[arg-type]
            text=str(text) if text is not None else None,
            file_paths=fp,
            raw_bytes=raw_bytes,
            image_bytes=image_bytes,
            raw_size=raw_size,
            image_size=image_size,
            _fingerprint=fav_id,
        ).with_search_index()
        return item, raw_ref, image_ref
    except Exception:
        return None


@dataclass(slots=True)
class FavoriteEntry:
    fav_id: str
    item: ClipboardItem
    raw_blob: str | None = None
    image_blob: str | None = None

    def __post_init__(self) -> None:
        self.item = self.item.with_db_id(None)


class FavoritesStore:
    def __init__(self, entries: list[FavoriteEntry] | None = None) -> None:
        self._entries: list[FavoriteEntry] = entries[:] if entries else []
        self._by_id: dict[str, FavoriteEntry] = {e.fav_id: e for e in self._entries}
        self._blob_prune_epoch: int = 1
        self._blob_pruned_epoch: int = 0
        self._lock = RLock()
        self._io_lock = RLock()

    @property
    def entries(self) -> list[FavoriteEntry]:
        with self._lock:
            return self._entries[:]

    def ids(self) -> list[str]:
        with self._lock:
            return [e.fav_id for e in self._entries]

    def contains(self, item: ClipboardItem) -> bool:
        fid = item_fingerprint(item)
        with self._lock:
            return fid in self._by_id

    def add_or_promote(self, item: ClipboardItem) -> str:
        fid = item_fingerprint(item)
        with self._lock:
            if fid in self._by_id:
                for i, e in enumerate(self._entries):
                    if e.fav_id == fid:
                        if i > 0:
                            self._entries.insert(0, self._entries.pop(i))
                        return fid
            entry = FavoriteEntry(fav_id=fid, item=item.prepared())
            self._entries.insert(0, entry)
            self._by_id[fid] = entry
            self._enforce_limit()
        return fid

    def remove_by_id(self, fav_id: str) -> bool:
        with self._lock:
            entry = self._by_id.pop(fav_id, None)
            if entry is None:
                return False
            for i, e in enumerate(self._entries):
                if e.fav_id == fav_id:
                    self._entries.pop(i)
                    if e.raw_blob or e.image_blob:
                        self._blob_prune_epoch += 1
                    return True
        return False

    def remove_many_by_id(self, fav_ids: list[str]) -> int:
        """Remove a group of favorites in one locked mutation."""
        targets = set(fav_ids)
        if not targets:
            return 0
        with self._lock:
            removed = 0
            kept: list[FavoriteEntry] = []
            for entry in self._entries:
                if entry.fav_id in targets:
                    removed += 1
                    self._by_id.pop(entry.fav_id, None)
                    if entry.raw_blob or entry.image_blob:
                        self._blob_prune_epoch += 1
                else:
                    kept.append(entry)
            if removed:
                self._entries = kept
            return removed

    def replace_item(self, old_item: ClipboardItem, new_item: ClipboardItem) -> bool:
        old_id = item_fingerprint(old_item)
        new_id = item_fingerprint(new_item)
        with self._lock:
            if old_id not in self._by_id:
                return False
            old_idx = -1
            new_idx = -1
            for i, e in enumerate(self._entries):
                if e.fav_id == old_id and old_idx < 0:
                    old_idx = i
                if e.fav_id == new_id and new_idx < 0:
                    new_idx = i
            if old_idx < 0:
                return False
            old_entry = self._entries[old_idx]
            replacement = FavoriteEntry(
                fav_id=new_id,
                item=new_item.prepared(),
                raw_blob=old_entry.raw_blob if new_item.raw_bytes is None else None,
                image_blob=old_entry.image_blob if new_item.image_bytes is None else None,
            )
            if (old_entry.raw_blob and not replacement.raw_blob) or (old_entry.image_blob and not replacement.image_blob):
                self._blob_prune_epoch += 1
            self._by_id.pop(old_id, None)
            self._by_id[new_id] = replacement
            if new_idx >= 0 and new_idx != old_idx:
                overwritten = self._entries[new_idx]
                if overwritten.raw_blob or overwritten.image_blob:
                    self._blob_prune_epoch += 1
                self._entries.pop(old_idx)
                if old_idx < new_idx:
                    new_idx -= 1
                self._entries[new_idx] = replacement
                return True
            self._entries[old_idx] = replacement
            return True

    def toggle(self, item: ClipboardItem) -> tuple[bool, str]:
        fid = item_fingerprint(item)
        with self._lock:
            if fid in self._by_id and self.remove_by_id(fid):
                return False, fid
            entry = FavoriteEntry(fav_id=fid, item=item.prepared())
            self._entries.insert(0, entry)
            self._by_id[fid] = entry
            self._enforce_limit()
            return True, fid

    def _enforce_limit(self) -> None:
        if len(self._entries) > MAX_FAVORITES:
            evicted = self._entries[MAX_FAVORITES:]
            del self._entries[MAX_FAVORITES:]
            for e in evicted:
                if self._by_id.get(e.fav_id) is e:
                    self._by_id.pop(e.fav_id, None)
                if e.raw_blob or e.image_blob:
                    self._blob_prune_epoch += 1

    def move(self, from_index: int, to_index: int) -> None:
        with self._lock:
            if from_index < 0 or from_index >= len(self._entries):
                return
            if to_index < 0:
                to_index = 0
            if to_index >= len(self._entries):
                to_index = len(self._entries) - 1
            if from_index == to_index:
                return
            e = self._entries.pop(from_index)
            self._entries.insert(to_index, e)

    def set_order(self, fav_ids_in_order: list[str]) -> None:
        with self._lock:
            lookup = {e.fav_id: e for e in self._entries}
            new_entries: list[FavoriteEntry] = []
            seen: set[str] = set()
            for fid in fav_ids_in_order:
                e = lookup.get(fid)
                if e is not None:
                    new_entries.append(e)
                    seen.add(fid)
            for e in self._entries:
                if e.fav_id not in seen:
                    new_entries.append(e)
            self._entries = new_entries

    def path(self) -> str:
        return os.path.join(default_app_dir(), "favorites.json")

    def _blob_dir(self) -> str:
        return os.path.join(default_app_dir(), "favorites_blobs")

    def _write_blob(self, b: bytes) -> str:
        digest = hashlib.sha1(b).hexdigest()
        d = self._blob_dir()
        os.makedirs(d, exist_ok=True)
        p = os.path.join(d, digest + ".bin")
        if not os.path.exists(p):
            temp_path = p + ".tmp"
            try:
                with open(temp_path, "wb") as f:
                    f.write(b)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp_path, p)
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass
        return digest

    def _read_blob(self, digest: str) -> bytes | None:
        p = os.path.join(self._blob_dir(), digest + ".bin")
        try:
            with open(p, "rb") as f:
                return f.read()
        except Exception:
            return None

    def _blob_size(self, digest: str) -> int:
        try:
            return os.path.getsize(os.path.join(self._blob_dir(), digest + ".bin"))
        except OSError:
            return 0

    def load_blobs(self, item: ClipboardItem) -> ClipboardItem:
        """Restore one favorite's payload without eagerly loading all favorites."""
        fid = item_fingerprint(item)
        with self._lock:
            entry = self._by_id.get(fid)
            if entry is None:
                return item
            raw_ref, image_ref = entry.raw_blob, entry.image_blob
        raw = item.raw_bytes if item.raw_bytes is not None else (self._read_blob(raw_ref) if raw_ref else None)
        image = item.image_bytes if item.image_bytes is not None else (self._read_blob(image_ref) if image_ref else None)
        return item.with_blobs(raw, image)

    def _prune_blobs(self, referenced: set[str]) -> None:
        d = self._blob_dir()
        if not os.path.isdir(d):
            return
        try:
            for name in os.listdir(d):
                if not name.endswith(".bin"):
                    continue
                if name[:-4] not in referenced:
                    try:
                        os.remove(os.path.join(d, name))
                    except Exception:
                        log.debug("删除未引用收藏 blob 失败: %s", name, exc_info=True)
        except Exception:
            log.debug("清理收藏 blob 目录异常", exc_info=True)

    def load(self) -> None:
        path = self.path()
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = {}
        raw_entries = data.get("favorites") if isinstance(data, dict) else None
        entries: list[FavoriteEntry] = []
        if isinstance(raw_entries, list):
            for row in raw_entries:
                if not isinstance(row, dict):
                    continue
                fav_id = str(row.get("id") or "")
                item_data = row.get("item")
                if not fav_id or not isinstance(item_data, dict):
                    continue
                decoded = _decode_item(item_data, fav_id, self._blob_size)
                if decoded is None:
                    continue
                item, raw_ref, image_ref = decoded
                entries.append(FavoriteEntry(fav_id=fav_id, item=item, raw_blob=raw_ref, image_blob=image_ref))
        with self._lock:
            self._entries = entries
            self._by_id = {e.fav_id: e for e in entries}
            self._blob_prune_epoch += 1

    def save(self) -> None:
        path = self.path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with self._io_lock:
            while True:
                pending_blobs: list[tuple[FavoriteEntry, bytes | None, bytes | None]] = []
                with self._lock:
                    for entry in self._entries:
                        need_raw = entry.item.raw_bytes if entry.item.raw_bytes is not None and entry.raw_blob is None else None
                        need_img = entry.item.image_bytes if entry.item.image_bytes is not None and entry.image_blob is None else None
                        if need_raw is not None or need_img is not None:
                            pending_blobs.append((entry, need_raw, need_img))
                    if not pending_blobs:
                        referenced: set[str] = set()
                        favorites: list[dict] = []
                        for entry in self._entries:
                            raw_ref = entry.raw_blob
                            image_ref = entry.image_blob
                            if raw_ref:
                                referenced.add(raw_ref)
                            if image_ref:
                                referenced.add(image_ref)
                            entry.item = entry.item.slim(fingerprint=entry.fav_id)
                            favorites.append({"id": entry.fav_id, "item": _encode_item(entry.item, raw_ref, image_ref)})
                        prune_epoch = self._blob_prune_epoch
                        need_prune = prune_epoch > self._blob_pruned_epoch
                        break

                written: list[tuple[FavoriteEntry, str | None, str | None]] = []
                for entry, need_raw, need_img in pending_blobs:
                    raw_ref = self._write_blob(need_raw) if need_raw is not None else None
                    image_ref = self._write_blob(need_img) if need_img is not None else None
                    written.append((entry, raw_ref, image_ref))

                with self._lock:
                    for entry, raw_ref, image_ref in written:
                        if raw_ref is not None and entry.raw_blob is None:
                            entry.raw_blob = raw_ref
                        if image_ref is not None and entry.image_blob is None:
                            entry.image_blob = image_ref
                        entry.item = entry.item.slim(fingerprint=entry.fav_id)

            data = {"favorites": favorites}
            temp_path = path + ".tmp"
            try:
                with open(temp_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp_path, path)
            finally:
                if os.path.exists(temp_path):
                    try:
                        os.remove(temp_path)
                    except OSError:
                        pass
            if need_prune:
                self._prune_blobs(referenced)
                with self._lock:
                    if self._blob_prune_epoch == prune_epoch:
                        self._blob_pruned_epoch = prune_epoch
