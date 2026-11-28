"""数据仓库：航次与货物走 SQLite，其余模块仍是进程内示例数据。

两种进程共用同一份 SQLite 文件：
- 未切换进程（`legacy`）的航次/货物存量存在 `legacy_records`，每次写入追加
  `legacy_event`，切换时按办理号补报；
- 新进程（`active`）的航次/货物读写 `records`。

两条车道的记录主键都是原数字编号，切换后旧工作台仍能用旧编号查看航次详情
和挂货结果；编号由 `next_id` 统一分配，避免两个进程各发各的号。
"""
from __future__ import annotations

from typing import Any

from app import db

MIGRATED_MODULES = db.MIGRATED_MODULES


class Store:
    def __init__(self) -> None:
        # 未迁移模块仍用进程内示例数据；航次/货物示例数据在 db 首次建库时进
        # legacy_records，因此这里不再复制它们，避免两份存量漂移。
        self._tables: dict[str, list[dict[str, Any]]] = {}

    def module_names(self) -> list[str]:
        from app.seed import SEED_ROWS

        return sorted(SEED_ROWS)

    def is_migrated(self, module: str) -> bool:
        return module in MIGRATED_MODULES

    # -- 读取 -------------------------------------------------------------
    def rows(self, module: str) -> list[dict[str, Any]]:
        if not self.is_migrated(module):
            return self._in_memory(module)
        if db.current_lane() == "legacy":
            return db.legacy_rows(module)
        return db.rows(module)

    def find(self, module: str, entry_id: int) -> dict[str, Any] | None:
        if not self.is_migrated(module):
            for row in self._in_memory(module):
                if int(row.get("id", 0)) == int(entry_id):
                    return row
            return None
        if db.current_lane() == "legacy":
            return db.legacy_row(module, int(entry_id))
        return db.row(module, int(entry_id))

    def _in_memory(self, module: str) -> list[dict[str, Any]]:
        from app.seed import SEED_ROWS

        if module not in self._tables:
            self._tables[module] = [dict(row) for row in SEED_ROWS.get(module, [])]
        return self._tables[module]

    # -- 写入 -------------------------------------------------------------
    def insert(self, module: str, entry: dict[str, Any]) -> dict[str, Any]:
        if not self.is_migrated(module):
            self._in_memory(module).append(entry)
            return entry
        entry["id"] = int(entry.get("id") or db.next_id(module))
        entry.setdefault("status", "")
        entry.setdefault("pending", False)
        entry.setdefault("abnormal", False)
        if db.current_lane() == "legacy":
            return db.write_legacy(module, entry, "create")
        return db.write_record(module, entry, origin="active")

    def update(self, module: str, entry: dict[str, Any]) -> dict[str, Any]:
        if not self.is_migrated(module):
            return entry
        if db.current_lane() == "legacy":
            return db.write_legacy(module, entry, "update")
        return db.write_record(module, entry, origin="active")

    # -- 概览 -------------------------------------------------------------
    def overview(self) -> dict[str, object]:
        modules: list[dict[str, object]] = []
        for name in self.module_names():
            rows = self.rows(name)
            modules.append({
                "name": name,
                "created": len(rows),
                "pending": sum(1 for row in rows if row.get("pending")),
                "abnormal": sum(1 for row in rows if row.get("abnormal")),
            })
        cards = [
            {"label": "业务模块", "value": len(modules)},
            {"label": "今日新增", "value": sum(int(item["created"]) for item in modules)},
            {"label": "待处理", "value": sum(int(item["pending"]) for item in modules)},
            {"label": "异常量", "value": sum(int(item["abnormal"]) for item in modules)},
        ]
        return {"cards": cards, "modules": modules}


store = Store()
