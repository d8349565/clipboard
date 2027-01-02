from __future__ import annotations

import json
import logging
import os
import sqlite3
import zlib
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Any, TypedDict

log = logging.getLogger(__name__)

from .models import ClipboardItem, ClipboardItemType, MAX_IMAGE_BYTES, MAX_RICH_RAW_BYTES, _RE_URL, _bytes_hash


class ImageCompactionStatus(TypedDict):
    last_id: int
    processed: int
    saved_bytes: int
    done: bool


_RAW_ENCODING_IDENTITY = "identity"
_RAW_ENCODING_ZLIB = "zlib"


class SQLiteHistoryStore:
    _TRIM_BATCH = 50
    _RAW_ENCODING_IDENTITY = _RAW_ENCODING_IDENTITY
    _RAW_ENCODING_ZLIB = _RAW_ENCODING_ZLIB

    def __init__(self, db_path: str) -> None:
        self._path = db_path
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.execute("PRAGMA journal_mode=WAL;")
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA temp_store=MEMORY;")
        self._conn.execute("PRAGMA cache_size=-16384;")
        if not str(db_path).startswith("\\\\"):
            self._conn.execute("PRAGMA mmap_size=134217728;")
        self._init_schema()
        self._count_hint = self.count()

    @property
    def path(self) -> str:
        return self._path

    def _init_schema(self) -> None:
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS clipboard_items (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              created_at_ms INTEGER NOT NULL,
              item_type TEXT NOT NULL,
              text TEXT,
              file_paths_json TEXT,
              raw_bytes BLOB,
              image_bytes BLOB,
              raw_encoding TEXT NOT NULL DEFAULT 'identity',
              raw_size INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_created_at ON clipboard_items(created_at_ms DESC)")
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_created_at_id ON clipboard_items(created_at_ms DESC, id DESC)"
        )
        cur = self._conn.execute("PRAGMA table_info(clipboard_items)")
        existing = {str(row[1]).lower() for row in cur.fetchall()}
        # Existing databases have NULL metadata and are read as identity.
        for col_name, col_type in (
            ("image_bytes", "BLOB"),
            ("raw_encoding", "TEXT"),
            ("raw_size", "INTEGER"),
            ("fingerprint", "TEXT"),
        ):
            if col_name not in existing:
                self._conn.execute(f"ALTER TABLE clipboard_items ADD COLUMN {col_name} {col_type}")
        self._conn.commit()

    def _ensure_column(self, column_name: str, column_type: str) -> None:
        cur = self._conn.execute("PRAGMA table_info(clipboard_items)")
        existing = {str(row[1]).lower() for row in cur.fetchall()}
        if column_name.lower() in existing:
            return
        self._conn.execute(f"ALTER TABLE clipboard_items ADD COLUMN {column_name} {column_type}")

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass

    def insert(self, item: ClipboardItem) -> int:
        row_id = self._do_insert(item)
        self._conn.commit()
        return row_id

    def insert_and_trim(self, item: ClipboardItem, limit: int) -> int:
        """Insert and periodically trim in one transaction.

        Trimming every clipboard event rescans the retained index. A small
        overflow window amortizes that work while load_recent still enforces
        the user-visible limit.
        """
        row_id = self._do_insert(item)
        self._count_hint += 1
        if limit > 0 and self._count_hint > limit + self._TRIM_BATCH:
            self._do_trim(limit)
            self._count_hint = limit
        self._conn.commit()
        return row_id

    def _do_insert(self, item: ClipboardItem) -> int:
        created_at_ms = int(item.created_at.timestamp() * 1000)
        file_paths_json = None
        if item.file_paths is not None:
            file_paths_json = json.dumps(list(item.file_paths), ensure_ascii=False)
        raw_bytes, raw_encoding, raw_size = _encode_raw_payload(item.item_type, item.raw_bytes)
        cur = self._conn.execute(
            "INSERT INTO clipboard_items(created_at_ms, item_type, text, file_paths_json, raw_bytes, image_bytes, raw_encoding, raw_size, fingerprint) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                created_at_ms,
                item.item_type,
                item.text,
                file_paths_json,
                raw_bytes,
                item.image_bytes,
                raw_encoding,
                raw_size,
                item._fingerprint,
            ),
        )
        return cur.lastrowid or 0

    def trim_to_limit(self, limit: int) -> None:
        if limit <= 0:
            return
        self._do_trim(limit)
        self._conn.commit()
        self._count_hint = min(self._count_hint, limit)

    def _do_trim(self, limit: int) -> None:
        row = self._conn.execute(
            "SELECT created_at_ms, id FROM clipboard_items ORDER BY created_at_ms DESC, id DESC LIMIT 1 OFFSET ?",
            (limit,),
        ).fetchone()
        if row is None:
            return
        cutoff_ms, cutoff_id = row
        self._conn.execute(
            "DELETE FROM clipboard_items WHERE created_at_ms < ? OR (created_at_ms = ? AND id <= ?)",
            (cutoff_ms, cutoff_ms, cutoff_id),
        )

    def clear(self) -> None:
        self._conn.execute("DELETE FROM clipboard_items")
        self._conn.commit()
        self._count_hint = 0
        try:
            self.vacuum()
        except Exception:
            log.warning("清空历史后 VACUUM 回收空间失败", exc_info=True)

    def replace_all(self, items: list[ClipboardItem]) -> None:
        self._conn.execute("BEGIN TRANSACTION")
        try:
            self._conn.execute("DELETE FROM clipboard_items")
            for item in items:
                self._do_insert(item)
            self._conn.commit()
            self._count_hint = len(items)
        except Exception:
            self._conn.rollback()
            raise

    def load_recent(self, limit: int, offset: int = 0) -> list[ClipboardItem]:
        if limit <= 0:
            return []
        cur = self._conn.execute(
            "SELECT id, created_at_ms, item_type, text, file_paths_json, raw_bytes, image_bytes, raw_encoding, raw_size FROM clipboard_items ORDER BY created_at_ms DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        items: list[ClipboardItem] = []
        for (
            row_id,
            created_at_ms,
            item_type,
            text,
            file_paths_json,
            raw_bytes,
            image_bytes,
            raw_encoding,
            stored_raw_size,
        ) in cur.fetchall():
            created_at = datetime.fromtimestamp(created_at_ms / 1000, tz=timezone.utc)
            file_paths = None
            if file_paths_json:
                try:
                    file_paths = tuple(json.loads(file_paths_json))
                except Exception:
                    file_paths = None
            coerced_type = _coerce_item_type(item_type)
            raw_bytes = _decode_raw_payload(coerced_type, raw_bytes, raw_encoding, stored_raw_size)
            raw_bytes, image_bytes = _sanitize_payload(coerced_type, raw_bytes, image_bytes)
            if coerced_type == "image" and not raw_bytes:
                continue
            items.append(
                ClipboardItem(
                    created_at=created_at,
                    item_type=coerced_type,
                    text=text,
                    file_paths=file_paths,
                    raw_bytes=raw_bytes,
                    image_bytes=image_bytes,
                    db_id=row_id,
                ).prepared()
            )
        return items

    def load_recent_slim(self, limit: int, offset: int = 0) -> list[ClipboardItem]:
        """Load recent items without blob data — only metadata for display."""
        if limit <= 0:
            return []
        cur = self._conn.execute(
            "SELECT id, created_at_ms, item_type, text, file_paths_json,"
            " LENGTH(raw_bytes), LENGTH(image_bytes), raw_encoding, raw_size, fingerprint FROM clipboard_items"
            " ORDER BY created_at_ms DESC, id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        )
        rows = cur.fetchall()
        items: list[ClipboardItem] = []
        append = items.append
        fromtimestamp = datetime.fromtimestamp
        utc = timezone.utc
        json_loads = json.loads
        valid_types = _VALID_ITEM_TYPES
        re_url_fullmatch = _RE_URL.fullmatch
        for (
            row_id,
            created_at_ms,
            item_type,
            text,
            file_paths_json,
            raw_len,
            img_len,
            raw_encoding,
            stored_raw_size,
            fingerprint,
        ) in rows:
            coerced_type: ClipboardItemType = item_type if item_type in valid_types else "unknown"
            if coerced_type == "image":
                raw_size = _slim_raw_size(coerced_type, raw_len, raw_encoding, stored_raw_size)
                if raw_size == 0:
                    continue
            else:
                raw_size = raw_len if raw_len and raw_len > 0 else 0
            file_paths = None
            if file_paths_json:
                try:
                    file_paths = tuple(json_loads(file_paths_json))
                except Exception:
                    file_paths = None
            source = "\n".join(file_paths) if coerced_type == "files" and file_paths else (text or "")
            if not source:
                search_index = ""
            elif (
                source.isascii()
                and "\n" not in source
                and "\r" not in source
                and "\t" not in source
                and "\v" not in source
                and "\f" not in source
                and "  " not in source
            ):
                search_index = source.strip().lower()
            else:
                search_index = " ".join(source.split()).lower()
            if coerced_type == "text":
                display_type = (
                    "link"
                    if search_index
                    and len(search_index) <= 2048
                    and search_index.startswith(("http://", "https://", "www."))
                    and re_url_fullmatch(search_index)
                    else "text"
                )
            else:
                display_type = coerced_type
            append(
                ClipboardItem(
                    created_at=fromtimestamp(created_at_ms / 1000, tz=utc),
                    item_type=coerced_type,
                    text=text,
                    file_paths=file_paths,
                    raw_bytes=None,
                    image_bytes=None,
                    db_id=row_id,
                    raw_size=raw_size,
                    image_size=img_len or 0,
                    _fingerprint=fingerprint,
                    _search_index=search_index,
                    _display_type=display_type,
                )
            )
        return items

    def load_blobs(self, db_id: int) -> tuple[bytes | None, bytes | None]:
        """Load raw_bytes and image_bytes for a single item by its DB id."""
        cur = self._conn.execute(
            "SELECT item_type, raw_bytes, image_bytes, raw_encoding, raw_size FROM clipboard_items WHERE id = ?",
            (db_id,),
        )
        row = cur.fetchone()
        if row is None:
            return None, None
        item_type, raw_bytes, image_bytes, raw_encoding, stored_raw_size = row
        coerced_type = _coerce_item_type(item_type)
        raw_bytes = _decode_raw_payload(coerced_type, raw_bytes, raw_encoding, stored_raw_size)
        if coerced_type == "image":
            raw_bytes, image_bytes = _sanitize_payload(coerced_type, raw_bytes, image_bytes)
            if not raw_bytes:
                return None, None
        return raw_bytes, image_bytes

    def update_text(self, db_id: int, text: str | None, fingerprint: str | None = None) -> None:
        """Update only the text field for an item (used by text editing)."""
        self._conn.execute(
            "UPDATE clipboard_items SET text = ?, fingerprint = ? WHERE id = ?",
            (text, fingerprint, db_id),
        )
        self._conn.commit()

    def delete_by_ids(self, db_ids: list[int]) -> int:
        ids = sorted({int(value) for value in db_ids if int(value) > 0})
        if not ids:
            return 0
        placeholders = ",".join("?" for _ in ids)
        cur = self._conn.execute(f"DELETE FROM clipboard_items WHERE id IN ({placeholders})", ids)
        self._conn.commit()
        deleted = max(0, int(cur.rowcount or 0))
        self._count_hint = max(0, self._count_hint - deleted)
        return deleted

    def count(self) -> int:
        cur = self._conn.execute("SELECT COUNT(*) FROM clipboard_items")
        row = cur.fetchone()
        return row[0] if row else 0

    def backup_to(self, target_path: str) -> None:
        os.makedirs(os.path.dirname(os.path.abspath(target_path)), exist_ok=True)
        destination = sqlite3.connect(target_path)
        try:
            self._conn.backup(destination)
        finally:
            destination.close()

    def compact_images(self, after_id: int = 0, limit: int = 8) -> ImageCompactionStatus:
        """Compress a bounded batch of legacy image rows.

        Rows are visited in ascending id order. ``last_id`` can be passed as
        ``after_id`` to resume the next batch. A row is only rewritten when a
        valid, smaller zlib representation is available.
        """
        if after_id < 0:
            raise ValueError("after_id must be >= 0")
        if limit <= 0:
            raise ValueError("limit must be > 0")

        cur = self._conn.execute(
            "SELECT id, raw_bytes, raw_encoding, raw_size"
            " FROM clipboard_items"
            " WHERE id > ? AND item_type = 'image'"
            " ORDER BY id ASC LIMIT ?",
            (after_id, limit + 1),
        )
        rows = cur.fetchall()
        has_more = len(rows) > limit
        rows = rows[:limit]
        last_id = after_id
        processed = 0
        saved_bytes = 0
        updates: list[tuple[bytes, str, int, int]] = []
        for row_id, raw_bytes, raw_encoding, stored_raw_size in rows:
            last_id = int(row_id)
            processed += 1
            if _normalize_encoding(raw_encoding) != self._RAW_ENCODING_IDENTITY:
                continue
            if raw_bytes is None:
                continue
            try:
                raw = bytes(raw_bytes)
            except Exception:
                continue
            if not raw or len(raw) > MAX_IMAGE_BYTES:
                continue
            try:
                compressed = zlib.compress(raw)
            except Exception:
                log.warning("压缩历史图片失败，跳过 id=%s", row_id, exc_info=True)
                continue
            if len(compressed) >= len(raw):
                # Adding size metadata keeps slim mode accurate without
                # changing the legacy payload.
                if stored_raw_size != len(raw):
                    updates.append((raw, self._RAW_ENCODING_IDENTITY, len(raw), int(row_id)))
                continue
            updates.append((compressed, self._RAW_ENCODING_ZLIB, len(raw), int(row_id)))
            saved_bytes += len(raw) - len(compressed)

        if updates:
            self._conn.execute("BEGIN TRANSACTION")
            try:
                self._conn.executemany(
                    "UPDATE clipboard_items SET raw_bytes = ?, raw_encoding = ?, raw_size = ? WHERE id = ?",
                    updates,
                )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

        return ImageCompactionStatus(
            last_id=last_id,
            processed=processed,
            saved_bytes=saved_bytes,
            done=not has_more,
        )

    def vacuum(self) -> None:
        """Checkpoint the WAL and reclaim free SQLite pages."""
        self._conn.commit()
        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        self._conn.execute("VACUUM;")
        self._conn.commit()


def _normalize_encoding(value: object) -> str:
    if value is None or value == "":
        return _RAW_ENCODING_IDENTITY
    if isinstance(value, bytes):
        try:
            value = value.decode("ascii")
        except UnicodeDecodeError:
            return ""
    if not isinstance(value, str):
        return ""
    return value.strip().lower()


def _encode_raw_payload(
    item_type: ClipboardItemType,
    raw_bytes: bytes | None,
) -> tuple[bytes | None, str, int]:
    """Encode only image DIB bytes, retaining the exact source on disk when
    compression does not reduce the payload.
    """
    if raw_bytes is None:
        return None, _RAW_ENCODING_IDENTITY, 0
    try:
        raw = bytes(raw_bytes)
    except Exception:
        return raw_bytes, _RAW_ENCODING_IDENTITY, 0
    raw_size = len(raw)
    if item_type != "image" or not raw or raw_size > MAX_IMAGE_BYTES:
        return raw, _RAW_ENCODING_IDENTITY, raw_size
    try:
        compressed = zlib.compress(raw, 3)
    except Exception:
        log.warning("压缩图片负载失败，保留原始字节", exc_info=True)
        return raw, _RAW_ENCODING_IDENTITY, raw_size
    if len(compressed) < raw_size:
        return compressed, _RAW_ENCODING_ZLIB, raw_size
    return raw, _RAW_ENCODING_IDENTITY, raw_size


def _decompress_zlib_bounded(payload: bytes, expected_size: object) -> bytes | None:
    """Decode one image with a hard output bound and strict stream checks."""
    if isinstance(expected_size, bool) or not isinstance(expected_size, int):
        return None
    if expected_size <= 0 or expected_size > MAX_IMAGE_BYTES:
        return None
    # New encoded rows are always smaller than the original. This also keeps
    # malformed rows with a huge compressed input from consuming unbounded
    # memory in the decoder.
    if not payload or len(payload) > MAX_IMAGE_BYTES:
        return None
    decoder = zlib.decompressobj()
    try:
        decoded = decoder.decompress(payload, expected_size + 1)
    except zlib.error:
        return None
    if len(decoded) != expected_size:
        return None
    # A bounded decompression must consume one complete zlib stream. Reject
    # truncated data, bytes after the stream, or output still buffered behind
    # the output limit.
    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        return None
    return decoded


def _decode_raw_payload(
    item_type: ClipboardItemType,
    raw_bytes: bytes | None,
    raw_encoding: object,
    raw_size: object,
) -> bytes | None:
    if item_type != "image":
        return raw_bytes
    if raw_bytes is None:
        return None
    try:
        raw = bytes(raw_bytes)
    except Exception:
        return None
    encoding = _normalize_encoding(raw_encoding)
    if encoding == _RAW_ENCODING_IDENTITY:
        return raw
    if encoding != _RAW_ENCODING_ZLIB:
        log.warning("未知图片编码 %r，跳过该图片负载", raw_encoding)
        return None
    return _decompress_zlib_bounded(raw, raw_size)


def _slim_raw_size(
    item_type: ClipboardItemType,
    stored_length: object,
    raw_encoding: object,
    stored_raw_size: object,
) -> int:
    try:
        raw_len = max(0, int(stored_length or 0))
    except (TypeError, ValueError, OverflowError):
        raw_len = 0
    encoding = _normalize_encoding(raw_encoding)
    if item_type != "image" or encoding == _RAW_ENCODING_IDENTITY:
        return raw_len
    if encoding != _RAW_ENCODING_ZLIB:
        return 0
    try:
        original_size = int(stored_raw_size)
    except (TypeError, ValueError, OverflowError):
        return 0
    if original_size <= 0 or original_size > MAX_IMAGE_BYTES or raw_len <= 0 or raw_len > MAX_IMAGE_BYTES:
        return 0
    return original_size


_VALID_ITEM_TYPES = frozenset(("text", "files", "image", "html", "rtf", "unknown"))


def _coerce_item_type(v: str) -> ClipboardItemType:
    if v in _VALID_ITEM_TYPES:
        return v  # type: ignore[return-value]
    return "unknown"


def _sanitize_payload(
    item_type: ClipboardItemType,
    raw_bytes: bytes | None,
    image_bytes: bytes | None,
) -> tuple[bytes | None, bytes | None]:
    if item_type in ("text", "files"):
        return raw_bytes, None
    if item_type in ("html", "rtf"):
        if raw_bytes is not None and len(raw_bytes) > MAX_RICH_RAW_BYTES:
            raw_bytes = None
        return raw_bytes, None
    if item_type == "image":
        if raw_bytes is not None and len(raw_bytes) > MAX_IMAGE_BYTES:
            return None, None
        return raw_bytes, None
    return raw_bytes, None


class AsyncSQLiteHistoryStore:
    """Serialize every SQLite operation on one dedicated worker thread."""

    def __init__(self, db_path: str) -> None:
        self._path = db_path
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ClipHistSQLite")
        self._backend: SQLiteHistoryStore | None = None
        self._closed = False

    @property
    def path(self) -> str:
        return self._path

    def _invoke(self, method: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
        if self._backend is None:
            self._backend = SQLiteHistoryStore(self._path)
        return getattr(self._backend, method)(*args, **kwargs)

    def submit(self, method: str, *args: Any, **kwargs: Any) -> Future:
        if self._closed:
            raise RuntimeError("history store is closed")
        return self._executor.submit(self._invoke, method, args, kwargs)

    def call(self, method: str, *args: Any, **kwargs: Any) -> Any:
        return self.submit(method, *args, **kwargs).result()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True

        def _close() -> None:
            if self._backend is not None:
                self._backend.close()

        try:
            self._executor.submit(_close).result()
        finally:
            self._executor.shutdown(wait=True, cancel_futures=False)
