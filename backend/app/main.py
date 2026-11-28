"""航次编排协作台 后端服务入口。

启动：uvicorn app.main:app --host 127.0.0.1 --port 8000
健康检查：GET /api/health

航次/货物已迁到 SQLite；其余模块仍在进程内示例数据里。
迁移期间用请求头 `X-Migration-Lane` 区分未切换进程（legacy）和新进程（active），
没带头的请求按部署状态判定。
"""
from __future__ import annotations

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.db import default_lane, reset_request_lane, set_request_lane
from app.routers import ROUTERS
from app.store import store

app = FastAPI(title="航次编排协作台", version="1.1.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def lane_middleware(request, call_next):
    """把请求头里的进程车道放进上下文，业务与迁移接口据此选存量视图。"""
    header = (request.headers.get("x-migration-lane") or "").strip().lower()
    token = set_request_lane(header if header in ("legacy", "active") else None)
    try:
        response = await call_next(request)
    finally:
        reset_request_lane(token)
    response.headers["X-Migration-Lane"] = request.headers.get(
        "x-migration-lane", default_lane()
    )
    return response


@app.get("/api/health")
def health() -> dict[str, object]:
    """健康检查：确认服务已经监听、示例数据已经就绪。"""
    return {
        "ok": True,
        "app": settings.app_name,
        "modules": len(store.module_names()),
        "lane": default_lane(),
        "db_path": settings.db_path,
    }


@app.get("/api/overview")
def overview() -> dict[str, object]:
    """运营概览：把各业务模块的待处理量汇总成看板卡片。"""
    return store.overview()


# 资源路由含 /api/{module}，必须放在 health / overview 之后注册，
# 否则固定路径会被动态路径抢先匹配。
for module in ROUTERS:
    app.include_router(module.router)
