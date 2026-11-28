"""存量迁移引擎：快照、切换、补报承接、回滚与迁移办理清单。

承接规则：
- 未切换进程登记/确认的航次和装货，快照之后的写入都在 `legacy_event` 里，
  切换时按办理号按原编号并入新库；
- 切换后新进程录的货在回滚时反向回填到未切换存量，保证原工作台用旧编号
  仍能打开这批装载；
- 同一办理号重复执行不产生第二份航次/装货，也不重新编号；
- 只要出现“只有货物引用、没有航次”的记录，切换和回滚都拒绝，且拒绝发生在
  落库之前，不留半成品。
"""
from __future__ import annotations

from typing import Any

from app import db

MIGRATED_MODULES = db.MIGRATED_MODULES
KIND_LABEL = {"voyage": "航次", "cargo": "装货"}


class MigrationRefused(Exception):
    """迁移被业务约束拒绝：接口返回 ok=false，而不是抛栈。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def as_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    text = str(value or "").strip()
    try:
        return int(text) if text else None
    except (TypeError, ValueError):
        return None


def entity_label(kind: str, entity_id: int | None) -> str:
    return f"{KIND_LABEL.get(kind, kind)}#{entity_id}"


def _lane_label(lane: str) -> str:
    return "新进程" if lane == "active" else "未切换进程"


def _describe(kind: str, entry: dict[str, Any]) -> str:
    if kind == "voyage":
        route = entry.get("航线编号") or "?"
        vessel = entry.get("船舶编号") or "?"
        return f"航线 {route} / 船舶 {vessel}"
    name = entry.get("货物品名") or "货物"
    pieces = entry.get("件数") or "?"
    return f"{name} ×{pieces}"


# ----------------------------------------------------------------------------
# 可见视图与承接计算
# ----------------------------------------------------------------------------

def target_view(batch: dict[str, Any]) -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
    """切换后新库应有的航次/装货：现有新库 + 快照 + 水位后的补报。"""
    voyages = {int(entry["id"]): entry for entry in db.rows("voyage")}
    cargos = {int(entry["id"]): entry for entry in db.rows("cargo")}
    for entry in db.snapshot_rows(batch["batch_no"], "voyage"):
        voyages[int(entry["id"])] = entry
    for entry in db.snapshot_rows(batch["batch_no"], "cargo"):
        cargos[int(entry["id"])] = entry
    for event in _pending_events(batch):
        if event["module"] == "voyage":
            voyages[int(event["entity_id"])] = dict(event["payload"], id=event["entity_id"])
        else:
            cargos[int(event["entity_id"])] = dict(event["payload"], id=event["entity_id"])
    return voyages, cargos


def legacy_view() -> tuple[dict[int, dict[str, Any]], dict[int, dict[str, Any]]]:
    """回滚后未切换进程应看到的视图：未切换存量 + 新进程写入反向回填。"""
    voyages = {int(entry["id"]): entry for entry in db.legacy_rows("voyage")}
    cargos = {int(entry["id"]): entry for entry in db.legacy_rows("cargo")}
    for entry in db.rows("voyage"):
        voyages[int(entry["id"])] = entry
    for entry in db.rows("cargo"):
        cargos[int(entry["id"])] = entry
    return voyages, cargos


def _orphans(voyages: dict[int, dict[str, Any]], cargos: dict[int, dict[str, Any]]) -> list[int]:
    orphan_ids: list[int] = []
    for cargo_id, cargo in cargos.items():
        voyage_id = as_int(cargo.get("装载航次"))
        if voyage_id is None:
            continue
        if voyage_id not in voyages:
            orphan_ids.append(int(cargo_id))
    return sorted(orphan_ids)


def _missing(
    batch_no: str, voyages: dict[int, dict[str, Any]], cargos: dict[int, dict[str, Any]]
) -> list[str]:
    missing: list[str] = []
    for row in db.carryover_rows(batch_no):
        pool = voyages if row["kind"] == "voyage" else cargos
        if int(row["entity_id"]) not in pool:
            missing.append(entity_label(row["kind"], row["entity_id"]))
    return missing


def _pending_events(batch: dict[str, Any]) -> list[dict[str, Any]]:
    """水位之后未切换进程的写入，按实体合并为最后一次，切换时按此承接。"""
    latest: dict[tuple[str, int], dict[str, Any]] = {}
    for event in db.legacy_events(int(batch["snapshot_seq"])):
        if event["module"] not in MIGRATED_MODULES:
            continue
        key = (event["module"], int(event["entity_id"]))
        if event["event"] == "delete":
            latest.pop(key, None)
            continue
        latest[key] = event
    return list(latest.values())


def _refuse(message: str, batch_no: str | None = None) -> None:
    if batch_no:
        db.update_batch(batch_no, status="blocked")
    raise MigrationRefused(message)



# ----------------------------------------------------------------------------
# 快照
# ----------------------------------------------------------------------------

def take_snapshot(batch_no: str, note: str | None = None) -> dict[str, Any]:
    batch_no = batch_no.strip()
    if not batch_no:
        raise MigrationRefused("迁移办理号不能为空")
    batch = db.ensure_batch(batch_no, note)
    if batch["status"] in ("switched", "snapshotting"):
        return checklist(batch_no)

    db.update_batch(batch_no, status="snapshotting")
    with db.LOCK:
        watermark = db.max_legacy_seq()
        for module in MIGRATED_MODULES:
            entries = db.legacy_rows(module)
            db.replace_snapshot_rows(batch_no, module, entries)
            for entry in entries:
                voyage_id = as_int(entry.get("装载航次")) if module == "cargo" else None
                db.upsert_carryover(
                    batch_no, module, int(entry["id"]),
                    voyage_id=voyage_id, lane="legacy",
                    reason="快照时未切换进程存量",
                )
    db.update_batch(
        batch_no,
        status="snapshotted",
        snapshot_seq=watermark,
        snapshot_at=db.utc_now(),
        note=note if note is not None else batch["note"],
    )
    return checklist(batch_no)


# ----------------------------------------------------------------------------
# 切换
# ----------------------------------------------------------------------------

def switch(batch_no: str, note: str | None = None) -> dict[str, Any]:
    batch_no = batch_no.strip()
    if not batch_no:
        raise MigrationRefused("迁移办理号不能为空")
    batch = db.get_batch(batch_no)
    if batch is None or batch["status"] == "rolled_back":
        # 没有快照，或回滚后同一办理号再次执行：重新取一份快照再切换。
        take_snapshot(batch_no, note)
        batch = db.get_batch(batch_no)
    assert batch is not None
    if batch["status"] == "switched":
        return checklist(batch_no)

    # 先在内存里算出“切换后新库视图”，有悬挂货物就不落库直接拒绝。
    voyages, cargos = target_view(batch)
    orphans = _orphans(voyages, cargos)
    missing = _missing(batch_no, voyages, cargos)
    if orphans:
        _refuse(
            "切换被拒绝，存在只有货物、没有航次的记录：" +
            "、".join(entity_label("cargo", item) for item in orphans),
            batch_no,
        )
    if missing:
        _refuse("切换被拒绝，承接清单未落到 SQLite：" + "、".join(missing), batch_no)

    db.update_batch(batch_no, status="switching")
    with db.LOCK:
        for module in MIGRATED_MODULES:
            for entry in db.snapshot_rows(batch_no, module):
                db.write_record(module, entry, origin="legacy", source_batch=batch_no)
        for event in _pending_events(batch):
            payload = dict(event["payload"])
            payload["id"] = int(event["entity_id"])
            db.write_record(event["module"], payload, origin="legacy", source_batch=batch_no)
            voyage_id = as_int(payload.get("装载航次")) if event["module"] == "cargo" else None
            db.upsert_carryover(
                batch_no, event["module"], int(event["entity_id"]),
                voyage_id=voyage_id, lane="legacy", reason="切换时承接补报",
            )

    db.update_batch(batch_no, status="switched", switched_at=db.utc_now(),
                    note=note if note is not None else batch["note"])
    db.set_state("active_lane", "active")
    db.set_state("active_batch", batch_no)
    return checklist(batch_no)


# ----------------------------------------------------------------------------
# 回滚
# ----------------------------------------------------------------------------

def rollback(batch_no: str, note: str | None = None) -> dict[str, Any]:
    batch_no = batch_no.strip()
    batch = db.get_batch(batch_no)
    if batch is None:
        raise MigrationRefused(f"迁移办理号 {batch_no} 不存在，无法回滚")
    if batch["status"] == "rolled_back":
        return checklist(batch_no)
    if batch["status"] != "switched":
        raise MigrationRefused(f"迁移办理号 {batch_no} 尚未切换，无需回滚")

    voyages, cargos = legacy_view()
    orphans = _orphans(voyages, cargos)
    if orphans:
        raise MigrationRefused(
            "回滚被拒绝，存在只有货物、没有航次的记录：" +
            "、".join(entity_label("cargo", item) for item in orphans)
        )

    with db.LOCK:
        # 切换后新进程写入的记录反向回填：原工作台按旧编号仍能打开详情和挂货结果。
        for module in MIGRATED_MODULES:
            for entry in db.rows(module):
                meta = db.row_meta(module, int(entry["id"])) or {}
                if meta.get("origin") != "active":
                    continue
                db.write_legacy(module, entry, "update")
                voyage_id = as_int(entry.get("装载航次")) if module == "cargo" else None
                db.upsert_carryover(
                    batch_no, module, int(entry["id"]),
                    voyage_id=voyage_id, lane="active",
                    reason="回滚时反向承接新进程写入",
                )
        # 回滚后的未切换存量固化为快照，下一轮同一办理号重跑结果一致。
        for module in MIGRATED_MODULES:
            db.replace_snapshot_rows(batch_no, module, db.legacy_rows(module))

    db.update_batch(batch_no, status="rolled_back", rolled_back_at=db.utc_now(),
                    note=note if note is not None else batch["note"])
    db.set_state("active_lane", "legacy")
    db.set_state("active_batch", "")
    return checklist(batch_no)


# ----------------------------------------------------------------------------
# 货物继续装载：关联办理清单并按原编号核对航次
# ----------------------------------------------------------------------------

def check_voyage_for_batch(batch_no: str, voyage_id: Any) -> dict[str, Any]:
    """核对办理清单所属批次里，该航次能否按原编号查到。"""
    batch = db.get_batch(batch_no.strip())
    if batch is None:
        raise MigrationRefused(f"迁移办理号 {batch_no} 不存在")
    if batch["status"] != "switched":
        raise MigrationRefused(
            f"迁移办理号 {batch_no} 未切换（当前 {batch['status']}），"
            "继续装载操作需在切换后关联清单执行"
        )
    original = as_int(voyage_id)
    if original is None:
        raise MigrationRefused(f"装载航次「{voyage_id}」不是原数字编号")
    voyage = db.row("voyage", original)
    if voyage is None:
        raise MigrationRefused(
            f"航次原编号 #{original} 在新库查不到，不能继续装载；"
            "请先核对迁移办理清单的承接结果"
        )
    return {"batch_no": batch["batch_no"], "voyage_id": original, "voyage": voyage}


def link_loading(batch_no: str, cargo: dict[str, Any]) -> dict[str, Any]:
    """把一笔装载关联到迁移办理清单，并回查航次原编号。"""
    voyage_id = as_int(cargo.get("装载航次"))
    if voyage_id is None:
        raise MigrationRefused(
            f"装货 #{cargo.get('id')} 未填写数字装载航次，无法关联迁移办理清单"
        )
    checked = check_voyage_for_batch(batch_no, voyage_id)
    db.upsert_carryover(
        batch_no.strip(), "cargo", int(cargo["id"]),
        voyage_id=voyage_id, lane="active",
        reason="继续装载关联迁移办理清单",
    )
    return {
        "batch_no": checked["batch_no"],
        "cargo_id": int(cargo["id"]),
        "voyage_id": voyage_id,
        "voyage_found": True,
        "voyage_status": checked["voyage"].get("status"),
        "carryover": "records:cargo:%s" % int(cargo["id"]),
    }


def voyage_with_cargo(voyage_id: int, batch_no: str | None = None) -> dict[str, Any] | None:
    """原工作台按旧数字编号打开航次详情和挂货结果（当前车道视图）。"""
    from app.store import store

    voyage = store.find("voyage", int(voyage_id))
    if voyage is None:
        return None
    loaded = [
        row for row in store.rows("cargo")
        if as_int(row.get("装载航次")) == int(voyage_id)
    ]
    if batch_no:
        db.upsert_carryover(
            batch_no.strip(), "voyage", int(voyage_id), voyage_id=None,
            lane=db.current_lane(), reason="查看航次详情与挂货结果",
        )
        for cargo in loaded:
            db.upsert_carryover(
                batch_no.strip(), "cargo", int(cargo["id"]),
                voyage_id=int(voyage_id), lane=db.current_lane(),
                reason="查看航次详情与挂货结果",
            )
    return {
        "voyage": voyage,
        "cargo": loaded,
        "cargo_count": len(loaded),
        "cargo_pieces": sum(
            int(row["件数"]) for row in loaded
            if str(row.get("件数") or "").strip().isdigit()
        ),
        "lane": db.current_lane(),
    }


# ----------------------------------------------------------------------------
# 回查与清单
# ----------------------------------------------------------------------------

def lookup(module: str, entry_id: int) -> dict[str, Any] | None:
    """按原编号读取当前车道可见的航次/装货记录。"""
    if module not in MIGRATED_MODULES:
        raise MigrationRefused(f"模块 {module} 不在迁移范围（仅 voyage / cargo）")
    from app.store import store

    return store.find(module, int(entry_id))


def verify(
    batch_no: str, kind: str | None = None, entity_id: int | None = None
) -> dict[str, Any]:
    """按原编号回查承接清单；可指定单个航次/装货做定向核对。"""
    batch = db.get_batch(batch_no)
    if batch is None:
        raise MigrationRefused(f"迁移办理号 {batch_no} 不存在")
    lane = db.default_lane()
    checks = []
    for row in db.carryover_rows(batch_no, kind):
        if entity_id is not None and int(row["entity_id"]) != int(entity_id):
            continue
        if lane == "legacy":
            record = db.legacy_row(row["kind"], row["entity_id"])
            slot = f"legacy_records:{row['kind']}:{row['entity_id']}"
        else:
            record = db.row(row["kind"], row["entity_id"])
            slot = f"records:{row['kind']}:{row['entity_id']}"
        meta = db.row_meta(row["kind"], row["entity_id"]) or {}
        checks.append({
            "kind": row["kind"],
            "kind_label": KIND_LABEL.get(row["kind"], row["kind"]),
            "entity_id": row["entity_id"],
            "voyage_id": row["voyage_id"],
            "expected_slot": slot,
            "found": record is not None,
            "status": record.get("status") if record else None,
            "origin": meta.get("origin"),
        })
    return {
        "batch_no": batch_no,
        "status": batch["status"],
        "lane": lane,
        "checks": checks,
        "all_found": all(item["found"] for item in checks) if checks else False,
    }


def _display_carryover(batch: dict[str, Any]) -> list[dict[str, Any]]:
    """清单里展示的承接集合：已登记的承接行 + 水位后尚未切换承接的补报实体。"""
    rows = { (row["kind"], int(row["entity_id"])): dict(row) for row in db.carryover_rows(batch["batch_no"]) }
    for event in _pending_events(batch):
        payload = event["payload"]
        key = (event["module"], int(event["entity_id"]))
        voyage_id = as_int(payload.get("装载航次")) if event["module"] == "cargo" else None
        if key in rows:
            rows[key]["pending"] = True
            continue
        rows[key] = {
            "batch_no": batch["batch_no"],
            "kind": event["module"],
            "entity_id": int(event["entity_id"]),
            "voyage_id": voyage_id,
            "lane": "legacy",
            "reason": "快照后补报，切换时承接",
            "recorded_at": event["recorded_at"],
        }
    return [rows[key] for key in sorted(rows)]


def checklist(batch_no: str) -> dict[str, Any]:
    batch = db.get_batch(batch_no)
    if batch is None:
        raise MigrationRefused(f"迁移办理号 {batch_no} 不存在")
    lane = db.default_lane()
    carryover = _display_carryover(batch)
    pending = _pending_events(batch)
    settled = batch["status"] in ("switched", "rolled_back")
    if settled and lane == "active":
        voyages, cargos = target_view(batch)
        orphans = _orphans(voyages, cargos)
        missing = _missing(batch_no, voyages, cargos)
    elif settled:
        voyages, cargos = legacy_view()
        orphans = _orphans(voyages, cargos)
        missing = []
    else:
        legacy_voyages, legacy_cargos = legacy_view()
        orphans = _orphans(legacy_voyages, legacy_cargos)
        missing = []

    view = db.row if lane == "active" else db.legacy_row
    entries = {
        (row["kind"], int(row["entity_id"])): view(row["kind"], row["entity_id"])
        for row in carryover
    }
    for event in pending:
        key = (event["module"], int(event["entity_id"]))
        if entries.get(key) is None:
            entries[key] = dict(event["payload"], id=event["entity_id"])

    return {
        "batch_no": batch["batch_no"],
        "status": batch["status"],
        "lane": lane,
        "note": batch["note"],
        "snapshot_seq": batch["snapshot_seq"],
        "snapshot_at": batch["snapshot_at"],
        "switched_at": batch["switched_at"],
        "rolled_back_at": batch["rolled_back_at"],
        "totals": {
            "carryover_voyage": sum(1 for row in carryover if row["kind"] == "voyage"),
            "carryover_cargo": sum(1 for row in carryover if row["kind"] == "cargo"),
            "pending_legacy_events": len(pending),
            "snapshot_rows": db.snapshot_count(batch_no),
        },
        "carryover": [
            {
                "kind": row["kind"],
                "kind_label": KIND_LABEL.get(row["kind"], row["kind"]),
                "entity_id": row["entity_id"],
                "voyage_id": row["voyage_id"],
                "description": _describe(row["kind"], entries.get((row["kind"], int(row["entity_id"])) or {},),
                ),
                "origin_lane": _lane_label(row["lane"]),
                "reason": row["reason"],
                "recorded_at": row["recorded_at"],
            }
            for row in carryover
        ],
        "legacy_events": [
            {
                "seq": event["seq"],
                "module": event["module"],
                "event": event["event"],
                "entity_id": event["entity_id"],
                "occurred_at": event["recorded_at"],
            }
            for event in pending
        ],
        "orphan_cargo": orphans,
        "missing": missing,
        "checklist": [
            {
                "step": 1,
                "title": "取快照并核对水位",
                "detail": "快照固化未切换进程的航次/装货存量及其写入水位；"
                          "同一办理号重复取快照不新增快照行。",
                "state": "done" if batch["snapshot_at"] else "pending",
            },
            {
                "step": 2,
                "title": "承接快照后的补报",
                "detail": "水位之后未切换进程登记的航次、同时提交的装载确认，"
                          "切换时按原编号一并进新库；同一办理号重跑不重复承接。",
                "state": "done" if settled else "pending",
            },
            {
                "step": 3,
                "title": "切换航次与装货存量",
                "detail": "快照存量与补报写入 SQLite，保留原数字编号；"
                          "原工作台按旧编号仍能打开航次详情和挂货结果。",
                "state": "done" if settled else "pending",
            },
            {
                "step": 4,
                "title": "承接校验",
                "detail": "承接清单中的航次和装货都能按原编号查到；"
                          "不允许只有货物引用而没有航次的记录。",
                "state": "done" if settled else "pending",
                "blocking": [*orphans, *missing],
            },
            {
                "step": 5,
                "title": "回滚预案",
                "detail": "同一办理号回滚：新进程后写的装载反向回填到未切换存量，"
                          "旧编号仍可回查。",
                "state": "done" if batch["status"] == "rolled_back" else "pending",
            },
        ],
    }


def summary() -> dict[str, Any]:
    return {
        "lane": db.default_lane(),
        "active_batch": db.active_batch(),
        "records": {m: len(db.rows(m)) for m in MIGRATED_MODULES},
        "legacy_records": {m: len(db.legacy_rows(m)) for m in MIGRATED_MODULES},
        "legacy_events": len(db.legacy_events(0)),
        "batches": db.list_batches(),
    }
