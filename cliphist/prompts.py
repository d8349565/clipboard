"""A small, independent library. Clipboard history retention never applies here."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from uuid import uuid4

from .models import ClipboardItem


UNCATEGORIZED = "未分类"
DEFAULT_CATEGORIES = ("写作", "编程", "办公", "翻译", "绘图")


@dataclass(frozen=True, slots=True)
class Prompt:
    id: str
    title: str
    category: str
    item: ClipboardItem
    pinned: bool = False

    def matches(self, query: str) -> bool:
        return not query or query in self.title.lower() or query in self.category.lower() or (
            query in (self.item._search_index or "")
        )


def _category_name(value: str) -> str:
    name = value.strip()
    if not name or name in ("全部", UNCATEGORIZED):
        raise ValueError("请换一个分类名称，「全部」和「未分类」已保留。")
    if len(name) > 24 or not name.isprintable():
        raise ValueError("分类名称最多 24 个字符，请去掉换行或特殊空格。")
    return name


class PromptStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path
        self.categories = DEFAULT_CATEGORIES
        self.entries: tuple[Prompt, ...] = ()
        self.error = ""
        if path is None:
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if data["version"] != 1 or not isinstance(data["categories"], list) or not isinstance(data["prompts"], list):
                raise ValueError
            categories = tuple(_category_name(name) for name in data["categories"])
            entries = []
            ids = set()
            for row in data["prompts"]:
                if not all(isinstance(row[k], str) and row[k].strip() for k in ("id", "title", "body")):
                    raise ValueError
                if row["id"] in ids or row["category"] not in (*categories, UNCATEGORIZED) or type(row["pinned"]) is not bool:
                    raise ValueError
                ids.add(row["id"])
                item = ClipboardItem(datetime.fromisoformat(row["updated"]), "text", text=row["body"]).prepared()
                entries.append(Prompt(row["id"], row["title"], row["category"], item, row["pinned"]))
            if len(set(categories)) != len(categories):
                raise ValueError
            self.categories, self.entries = categories, tuple(entries)
        except FileNotFoundError:
            pass
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            self.error = "提示词库读取失败，已停止写入。请检查 prompts.json 后重启。"

    def _commit(self, entries: list[Prompt], categories: tuple[str, ...]) -> None:
        if self.error:
            raise OSError(self.error)
        entries.sort(key=lambda p: not p.pinned)  # stable within each group
        if self.path is not None:
            data = {
                "version": 1,
                "categories": categories,
                "prompts": [
                    dict(id=p.id, title=p.title, category=p.category, body=p.item.text,
                         updated=p.item.created_at.isoformat(), pinned=p.pinned)
                    for p in entries
                ],
            }
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # Publish the new in-memory snapshot only after a successful atomic replace.
            tmp = NamedTemporaryFile("w", encoding="utf-8", dir=self.path.parent, delete=False)
            try:
                with tmp:
                    json.dump(data, tmp, ensure_ascii=False, indent=2)
                    tmp.flush()
                    os.fsync(tmp.fileno())
                os.replace(tmp.name, self.path)
            finally:
                Path(tmp.name).unlink(missing_ok=True)
        self.entries, self.categories = tuple(entries), categories

    def save(self, title: str, body: str, category: str, original: Prompt | None = None) -> Prompt:
        if not body.strip():
            raise ValueError("请填写提示词正文。")
        category = category.strip() or UNCATEGORIZED
        categories = self.categories
        if category != UNCATEGORIZED:
            category = _category_name(category)
            category = next((c for c in categories if c.casefold() == category.casefold()), category)
            if category not in categories:
                categories += (category,)
        item = ClipboardItem(ClipboardItem.now_utc(), "text", text=body).prepared()
        prompt = Prompt(
            original.id if original else uuid4().hex,
            title.strip() or body.lstrip().splitlines()[0][:36].strip(),
            category, item, original.pinned if original else False,
        )
        self._commit([prompt, *(p for p in self.entries if p.id != prompt.id)], categories)
        return prompt

    def delete(self, prompt: Prompt) -> None:
        self._commit([p for p in self.entries if p.id != prompt.id], self.categories)

    def toggle_pin(self, prompt: Prompt) -> None:
        updated = replace(prompt, pinned=not prompt.pinned)
        self._commit([updated, *(p for p in self.entries if p.id != prompt.id)], self.categories)

    def save_category(self, name: str, original: str | None = None) -> str:
        name = _category_name(name)
        if any(c != original and c.casefold() == name.casefold() for c in self.categories):
            raise ValueError("已有同名分类。")
        if original is None:
            self._commit(list(self.entries), (*self.categories, name))
        else:
            self._move_category(original, name)
        return name

    def delete_category(self, name: str) -> None:
        self._move_category(name, UNCATEGORIZED)

    def _move_category(self, old: str, new: str) -> None:
        if old not in self.categories:
            raise ValueError("请选择要修改的分类。")
        categories = tuple(new if c == old else c for c in self.categories if c != old or new != UNCATEGORIZED)
        entries = [replace(p, category=new) if p.category == old else p for p in self.entries]
        self._commit(entries, categories)
