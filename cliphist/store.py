from __future__ import annotations

from collections import Counter, deque
from dataclasses import replace
from datetime import datetime, timezone
from threading import RLock
from typing import Deque, Iterator

from .models import ClipboardItem, content_fingerprint


class ClipboardHistory:
    def __init__(self, max_items: int = 200, max_blob_bytes: int = 256 * 1024 * 1024) -> None:
        if max_items <= 0:
            raise ValueError("max_items must be > 0")
        if max_blob_bytes < 0:
            raise ValueError("max_blob_bytes must be >= 0")
        self._max_items = max_items
        self._max_blob_bytes = max_blob_bytes
        self._items: Deque[ClipboardItem] = deque(maxlen=max_items)
        self._blob_bytes_total = 0
        self._by_record_key: dict[object, ClipboardItem] = {}
        self._lock = RLock()

    @property
    def max_items(self) -> int:
        return self._max_items

    def _rebuild_indices(self) -> None:
        total = 0
        by_key: dict[object, ClipboardItem] = {}
        for item in self._items:
            raw = item.raw_bytes
            img = item.image_bytes
            if raw is not None:
                total += len(raw)
            if img is not None:
                total += len(img)
            by_key[item.record_key] = item
        self._blob_bytes_total = total
        self._by_record_key = by_key

    def set_max_items(self, max_items: int) -> None:
        if max_items <= 0:
            raise ValueError("max_items must be > 0")
        with self._lock:
            if max_items == self._max_items:
                return
            items = list(self._items)[:max_items]
            self._max_items = max_items
            self._items = deque(items, maxlen=max_items)
            self._rebuild_indices()

    def reset(self, items: list[ClipboardItem]) -> None:
        with self._lock:
            self._items = deque(items[: self._max_items], maxlen=self._max_items)
            self._rebuild_indices()

    @staticmethod
    def _item_blob_bytes(item: ClipboardItem) -> int:
        raw = item.raw_bytes
        img = item.image_bytes
        return (len(raw) if raw is not None else 0) + (len(img) if img is not None else 0)

    def _enforce_blob_budget(self) -> None:
        if len(self._items) <= 1 or self._blob_bytes_total <= self._max_blob_bytes:
            return
        total = self._blob_bytes_total
        items_list = list(self._items)
        newest = items_list[0]
        kept_reversed: list[ClipboardItem] = []
        for item in reversed(items_list[1:]):
            blob_size = self._item_blob_bytes(item)
            if total > self._max_blob_bytes and blob_size > 0:
                total -= blob_size
                self._by_record_key.pop(item.record_key, None)
                continue
            kept_reversed.append(item)
        self._items = deque([newest, *reversed(kept_reversed)], maxlen=self._max_items)
        self._blob_bytes_total = total

    def add(self, item: ClipboardItem) -> bool:
        with self._lock:
            if self._items and self._items[0].dedupe_key() == item.dedupe_key():
                return False
            if len(self._items) == self._max_items:
                evicted = self._items.pop()
                self._blob_bytes_total -= self._item_blob_bytes(evicted)
                if self._by_record_key.get(evicted.record_key) is evicted:
                    self._by_record_key.pop(evicted.record_key, None)
            self._items.appendleft(item)
            self._by_record_key[item.record_key] = item
            self._blob_bytes_total += self._item_blob_bytes(item)
            self._enforce_blob_budget()
            return True

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._by_record_key.clear()
            self._blob_bytes_total = 0

    def contains_record(self, item: ClipboardItem) -> bool:
        with self._lock:
            current = self._by_record_key.get(item.record_key)
            return (
                current is not None
                and current.db_id == item.db_id
                and current._fingerprint == item._fingerprint
            )

    def edit_item(
        self, old_item: ClipboardItem, new_item: ClipboardItem, *, from_favorites: bool
    ) -> ClipboardItem | None:
        with self._lock:
            index = None
            if old_item.record_key in self._by_record_key:
                index = next(
                    (i for i, current in enumerate(self._items) if current.record_key is old_item.record_key),
                    None,
                )
            if index is None and from_favorites and old_item._fingerprint:
                # Favorites retain the capture time; SQLite stores whole milliseconds.
                created_ms = int(old_item.created_at.timestamp() * 1000)
                stored_time = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc)
                for candidate, current in enumerate(self._items):
                    if current.created_at not in (old_item.created_at, stored_time):
                        continue
                    if current._fingerprint is None and current.needs_blob_load:
                        continue
                    if content_fingerprint(current) == old_item._fingerprint:
                        if index is not None:
                            return None
                        index = candidate
            if index is None:
                return None
            current = self._items[index]
            updated = replace(
                new_item, record_key=current.record_key, db_id=current.db_id, created_at=current.created_at
            )
            self._items[index] = updated
            self._by_record_key[updated.record_key] = updated
            self._blob_bytes_total += self._item_blob_bytes(updated) - self._item_blob_bytes(current)
            return current

    def mark_persisted(self, original: ClipboardItem, row_id: int) -> ClipboardItem | None:
        with self._lock:
            if original.record_key not in self._by_record_key:
                return None
            for index, current in enumerate(self._items):
                if current.record_key is original.record_key:
                    stored = current.prepared().with_db_id(row_id).slim()
                    self._items[index] = stored
                    self._by_record_key[stored.record_key] = stored
                    self._blob_bytes_total += self._item_blob_bytes(stored) - self._item_blob_bytes(current)
                    return stored
        return None

    def remove_many_items(self, items: list[ClipboardItem]) -> list[ClipboardItem]:
        if not items:
            return []
        keys = {item.record_key for item in items}
        with self._lock:
            removed: list[ClipboardItem] = []
            kept: list[ClipboardItem] = []
            for current in self._items:
                if current.record_key in keys:
                    removed.append(current)
                    self._by_record_key.pop(current.record_key, None)
                    self._blob_bytes_total -= self._item_blob_bytes(current)
                else:
                    kept.append(current)
            self._items = deque(kept, maxlen=self._max_items)
            return removed

    def remove_many(self, items: list[ClipboardItem]) -> int:
        """Remove exact records and resolve content-only requests once per item."""
        with self._lock:
            targets = [item for item in items if item.record_key in self._by_record_key]
            selected_keys = {item.record_key for item in targets}
            missing = Counter(
                item._fingerprint for item in items if item.record_key not in self._by_record_key and item._fingerprint
            )
            if missing:
                for current in self._items:
                    if current.record_key not in selected_keys and missing[current._fingerprint] > 0:
                        targets.append(current)
                        missing[current._fingerprint] -= 1
            return len(self.remove_many_items(targets))

    def items(self) -> list[ClipboardItem]:
        with self._lock:
            return list(self._items)

    def __iter__(self) -> Iterator[ClipboardItem]:
        return iter(self.items())
