"""存量迁移接口：快照、切换、回滚、办理清单、原编号回查与航次详情。

调用方可用 `X-Migration-Lane: legacy|active` 声明自己属于哪个进程，或直接用
`?lane=` 参数；未声明时按部署状态（state.active_lane）判定。切换和回滚只认
办理号，同一办理号重复执行只返回同一份结果。
"""
from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException, Query

from app import db
from app.migration import engine
from app.schemas_migration import MigrationBatchPayload, MigrationResult

router = APIRouter(prefix="/api/migration", tags=["存量迁移"])


def _result(payload: dict, message: str) -> MigrationResult:
    return MigrationResult(
        ok=True,
        message=message,
        batch_no=payload["batch_no"],
        status=payload["status"],
        lane=payload["lane"],
        checklist=payload,
    )


@router.get("/summary")
def summary() -> dict:
    return engine.summary()


@router.post("/snapshot", response_model=MigrationResult)
def take_snapshot(payload: MigrationBatchPayload) -> MigrationResult:
    try:
        checklist = engine.take_snapshot(payload.batch_no, payload.note)
    except engine.MigrationRefused as exc:
        return MigrationResult(ok=False, message=exc.message)
    return _result(checklist, f"迁移办理号 {checklist['batch_no']} 快照完成")


@router.post("/switch", response_model=MigrationResult)
def switch(payload: MigrationBatchPayload) -> MigrationResult:
    try:
        checklist = engine.switch(payload.batch_no, payload.note)
    except engine.MigrationRefused as exc:
        return MigrationResult(ok=False, message=exc.message)
    return _result(checklist, f"迁移办理号 {checklist['batch_no']} 已切换")


@router.post("/rollback", response_model=MigrationResult)
def rollback(payload: MigrationBatchPayload) -> MigrationResult:
    try:
        checklist = engine.rollback(payload.batch_no, payload.note)
    except engine.MigrationRefused as exc:
        return MigrationResult(ok=False, message=exc.message)
    return _result(checklist, f"迁移办理号 {checklist['batch_no']} 已回滚")


@router.get("/batches/{batch_no}", response_model=MigrationResult)
def checklist(batch_no: str) -> MigrationResult:
    try:
        payload = engine.checklist(batch_no)
    except engine.MigrationRefused as exc:
        return MigrationResult(ok=False, message=exc.message)
    return _result(payload, f"迁移办理号 {payload['batch_no']} 清单")


@router.get("/batches/{batch_no}/verify")
def verify(
    batch_no: str,
    kind: str | None = Query(default=None, pattern="voyage|cargo"),
    entity_id: int | None = Query(default=None),
) -> dict:
    try:
        return engine.verify(batch_no, kind, entity_id)
    except engine.MigrationRefused as exc:
        return {"ok": False, "message": exc.message, "batch_no": batch_no}


@router.get("/records/{module}/{entry_id}")
def lookup(
    module: str,
    entry_id: int,
    lane: str | None = Query(default=None, pattern="legacy|active"),
    x_migration_lane: str | None = Header(default=None, alias="X-Migration-Lane"),
) -> dict:
    """原编号直查：迁移办理核对用，可显式指定车道核对旧编号。"""
    token = None
    try:
        chosen = lane or x_migration_lane
        if chosen in ("legacy", "active"):
            token = db.set_request_lane(chosen)
        record = engine.lookup(module, entry_id)
        if record is None:
            return {
                "ok": False,
                "found": False,
                "lane": db.current_lane(),
                "message": f"{module} #{entry_id} 在 {db.current_lane()} 车道查不到",
            }
        return {"ok": True, "found": True, "lane": db.current_lane(), "entry": record}
    except engine.MigrationRefused as exc:
        return {"ok": False, "found": False, "message": exc.message}
    finally:
        if token is not None:
            db.reset_request_lane(token)


@router.get("/voyages/{voyage_id}/detail")
def voyage_detail(
    voyage_id: int,
    batch_no: str | None = Query(default=None),
    lane: str | None = Query(default=None, pattern="legacy|active"),
    x_migration_lane: str | None = Header(default=None, alias="X-Migration-Lane"),
) -> dict:
    """原工作台按旧数字编号打开航次详情和挂货结果。"""
    token = None
    try:
        chosen = lane or x_migration_lane
        if chosen in ("legacy", "active"):
            token = db.set_request_lane(chosen)
        detail = engine.voyage_with_cargo(voyage_id, batch_no)
        if detail is None:
            raise HTTPException(status_code=404, detail=f"航次 {voyage_id} 在当前车道查不到")
        return {"ok": True, **detail}
    finally:
        if token is not None:
            db.reset_request_lane(token)
