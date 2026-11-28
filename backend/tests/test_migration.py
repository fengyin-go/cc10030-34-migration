"""存量迁移测试：快照后补报承接、原编号回查、幂等切换、回滚与悬挂货物拦截。"""
from __future__ import annotations

import pytest

from app import db
from app.migration import engine
from app.services.cargo import CargoService
from app.services.voyage import VoyageService
from app.store import store


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """每个用例独立库文件，避免迁移状态串场。"""
    monkeypatch.setenv("VOYAGE_DB_PATH", str(tmp_path / "app.sqlite3"))
    db.reset_connection()
    yield
    db.reset_connection()


def legacy_create_voyage(route_id: int = 3) -> dict:
    token = db.set_request_lane("legacy")
    try:
        entry, missing = VoyageService().create_entry({
            "船舶编号": 3,
            "航线编号": route_id,
            "计划离港": "2026-12-20",
        })
    finally:
        db.reset_request_lane(token)
    assert entry is not None, missing
    return entry


def legacy_create_loaded_cargo(voyage_id: int) -> dict:
    token = db.set_request_lane("legacy")
    try:
        cargo, missing = CargoService().create_entry({
            "货物品名": "钢材",
            "托运方": "甲",
            "件数": "10",
            "装载航次": voyage_id,
        })
        assert cargo is not None, missing
        CargoService().run_action(cargo["id"], "确认装载")
    finally:
        db.reset_request_lane(token)
    return cargo


def test_snapshot_then_switch_carries_route3_voyage_and_cargo():
    """快照后补报航线3航次 + 同时确认装载的货物，切换后都按原编号在。"""
    engine.take_snapshot("MB-1")
    voyage = legacy_create_voyage(3)
    cargo = legacy_create_loaded_cargo(voyage["id"])

    switched = engine.switch("MB-1")
    assert switched["status"] == "switched"
    assert switched["lane"] == "active"

    checks = engine.verify("MB-1")["checks"]
    voyage_check = next(c for c in checks if c["kind"] == "voyage" and c["entity_id"] == voyage["id"])
    cargo_check = next(c for c in checks if c["kind"] == "cargo" and c["entity_id"] == cargo["id"])
    assert voyage_check["found"] and voyage_check["expected_slot"] == f"records:voyage:{voyage['id']}"
    assert cargo_check["found"] and cargo_check["voyage_id"] == voyage["id"]
    assert all(c["found"] for c in checks)


def test_legacy_workbench_opens_original_number_after_switch():
    """原工作台用旧数字编号仍能打开航次详情和挂货结果。"""
    engine.take_snapshot("MB-2")
    voyage = legacy_create_voyage(3)
    cargo = legacy_create_loaded_cargo(voyage["id"])
    engine.switch("MB-2")

    token = db.set_request_lane("legacy")
    try:
        detail = engine.voyage_with_cargo(voyage["id"], batch_no="MB-2")
    finally:
        db.reset_request_lane(token)
    assert detail is not None
    assert detail["voyage"]["id"] == voyage["id"]
    assert detail["cargo_count"] == 1
    assert detail["cargo"][0]["id"] == cargo["id"]
    assert detail["cargo"][0]["status"] == "已装载"


def test_orphan_cargo_blocks_switch():
    """只有货物引用、没有航次时，切换必须拒绝且不落半成品。"""
    engine.take_snapshot("MB-3")
    # 直接写一笔引用不存在航次的未切换货物，模拟悬挂引用。
    db.write_legacy("cargo", {
        "id": 90, "货物品名": "悬空货", "托运方": "托", "件数": "1",
        "装载航次": 91, "status": "草稿", "pending": True, "abnormal": False,
    }, "create")
    refused = pytest.raises(engine.MigrationRefused)
    with refused as exc:
        engine.switch("MB-3")
    assert "只有货物、没有航次" in str(exc.value)
    assert db.get_batch("MB-3")["status"] == "blocked"
    assert db.row("cargo", 90) is None


def test_repeat_same_batch_keeps_single_copy():
    """同一办理号再次执行切换，仍只有一份该航次和 2 件货。"""
    engine.take_snapshot("MB-4")
    voyage = legacy_create_voyage(3)
    legacy_create_loaded_cargo(voyage["id"])
    engine.switch("MB-4")

    token = db.set_request_lane("active")
    try:
        new_ids = []
        for index in range(2):
            cargo, missing = CargoService().create_entry({
                "货物品名": f"钢板{index + 1}",
                "托运方": "乙",
                "件数": "1",
                "装载航次": voyage["id"],
                "迁移办理号": "MB-4",
            })
            assert cargo is not None, missing
            new_ids.append(cargo["id"])
    finally:
        db.reset_request_lane(token)

    engine.switch("MB-4")
    engine.switch("MB-4")

    voyages = [row for row in db.rows("voyage") if str(row.get("航线编号")) == "3"]
    assert [row["id"] for row in voyages] == [voyage["id"]]
    cargoes = [
        row for row in db.rows("cargo")
        if str(row.get("装载航次")) == str(voyage["id"])
    ]
    assert len(cargoes) == 3  # 补报 1 件 + 新进程 2 件
    assert len({row["id"] for row in cargoes}) == 3
    rows = engine.checklist("MB-4")["carryover"]
    keys = [(row["kind"], row["entity_id"]) for row in rows]
    assert len(keys) == len(set(keys))


def test_rollback_backfills_new_process_cargo_for_legacy():
    """回滚后新进程录的 2 件货仍能在原工作台按旧编号回查。"""
    engine.take_snapshot("MB-5")
    voyage = legacy_create_voyage(3)
    engine.switch("MB-5")

    token = db.set_request_lane("active")
    new_ids = []
    try:
        for index in range(2):
            cargo, missing = CargoService().create_entry({
                "货物品名": f"钢板{index + 1}",
                "托运方": "乙",
                "件数": "1",
                "装载航次": voyage["id"],
                "迁移办理号": "MB-5",
            })
            assert cargo is not None, missing
            new_ids.append(cargo["id"])
    finally:
        db.reset_request_lane(token)

    rolled = engine.rollback("MB-5")
    assert rolled["status"] == "rolled_back"

    token = db.set_request_lane("legacy")
    try:
        detail = engine.voyage_with_cargo(voyage["id"])
    finally:
        db.reset_request_lane(token)
    assert detail is not None
    assert {row["id"] for row in detail["cargo"]} >= {*new_ids}
    for cargo_id in new_ids:
        assert store.find("cargo", cargo_id) is not None


def test_loading_after_switch_requires_batch_and_original_voyage():
    """继续装载必须关联迁移办理清单，并核对航次原编号。"""
    voyage = legacy_create_voyage(3)
    token = db.set_request_lane("legacy")
    try:
        engine.take_snapshot("MB-6")
    finally:
        db.reset_request_lane(token)

    active = db.set_request_lane("active")
    try:
        missing_batch = CargoService().create_entry({
            "货物品名": "未关联货",
            "托运方": "丙",
            "件数": "1",
            "装载航次": voyage["id"],
            "迁移办理号": "MB-不存在",
        })
        assert missing_batch[0] is None
        assert "不存在" in str(missing_batch[1])

        # 未切换前不允许继续装载
        engine.switch("MB-6")
        linked = CargoService().create_entry({
            "货物品名": "钢板",
            "托运方": "乙",
            "件数": "1",
            "装载航次": voyage["id"],
            "迁移办理号": "MB-6",
        })
        assert linked[0] is not None
        assert linked[0]["migration_link"] == f"records:cargo:{linked[0]['id']}"
    finally:
        db.reset_request_lane(active)


def test_checklist_states_pending_carryover_before_switch():
    """清单在切换前就列出水位后的补报事件，供操作员核对承接范围。"""
    engine.take_snapshot("MB-7")
    voyage = legacy_create_voyage(3)
    legacy_create_loaded_cargo(voyage["id"])
    checklist = engine.checklist("MB-7")
    assert checklist["status"] == "snapshotted"
    # 航次登记 + 货物登记 + 确认装载：按实体合并为 2 条待承接补报
    assert checklist["totals"]["pending_legacy_events"] == 2
    carried = {(row["kind"], row["entity_id"]) for row in checklist["carryover"]}
    assert ("voyage", voyage["id"]) in carried
    assert checklist["lane"] == "legacy"
    assert any(row["entity_id"] == voyage["id"] for row in checklist["carryover"])


def test_same_batch_repeat_execution_keeps_one_voyage_two_cargo():
    """当前迁移办理号被再次执行后，仍只有一份该航次和 2 件货。"""
    engine.take_snapshot("MB-8")
    voyage = legacy_create_voyage(3)
    engine.switch("MB-8")

    token = db.set_request_lane("active")
    try:
        for index in range(2):
            cargo, missing = CargoService().create_entry({
                "货物品名": f"钢卷{index + 1}",
                "托运方": "乙",
                "件数": "1",
                "装载航次": voyage["id"],
                "迁移办理号": "MB-8",
            })
            assert cargo is not None, missing
    finally:
        db.reset_request_lane(token)

    engine.rollback("MB-8")
    engine.switch("MB-8")
    engine.switch("MB-8")

    voyages = [row for row in db.rows("voyage") if str(row.get("航线编号")) == "3"]
    assert [row["id"] for row in voyages] == [voyage["id"]]
    cargoes = [
        row for row in db.rows("cargo")
        if str(row.get("装载航次")) == str(voyage["id"])
    ]
    # 回滚后同一办理号再执行：保护性检查不做二次承接，只有新进程那 2 件。
    assert len(cargoes) == 2
    assert len({row["id"] for row in cargoes}) == 2

    token = db.set_request_lane("legacy")
    try:
        detail = engine.voyage_with_cargo(voyage["id"])
    finally:
        db.reset_request_lane(token)
    assert detail is not None
    assert detail["voyage"]["id"] == voyage["id"]
    assert detail["cargo_count"] == 2
