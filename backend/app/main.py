from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging
from pathlib import Path
from typing import Optional, Tuple

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import is_valid_dashboard_token, router as api_router
from app.config import settings
from app.database import AsyncSessionLocal, init_db
from app.logging_config import setup_logging
from app.services.runtime_config import ensure_defaults, log_system, prune_old_system_logs
from app.strategy.coordinator import execution_coordinator
from app.strategy.engine import trading_engine

setup_logging()
scheduler = AsyncIOScheduler(timezone="Asia/Seoul")


async def _job_monitor_positions():
    async with AsyncSessionLocal() as db:
        await execution_coordinator.monitor_positions(db)


async def _job_scan_and_trade():
    async with AsyncSessionLocal() as db:
        await execution_coordinator.run_scan_and_trade(db, force_ignore_hours=False)


async def _job_refresh_context():
    await trading_engine.refresh_market_context()


async def _job_daily_reports():
    async with AsyncSessionLocal() as db:
        await trading_engine.generate_ollama_reports(db)


async def _job_prune_system_logs():
    async with AsyncSessionLocal() as db:
        await prune_old_system_logs(db)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.validate_runtime_bind_security()
    await init_db()
    async with AsyncSessionLocal() as db:
        await ensure_defaults(db)
        await log_system(db, "INFO", "system", "토스증권 AI 자동매매 백엔드 기동 완료")

    # Schedule Korean regular market jobs (Mon-Fri)
    scheduler.add_job(_job_refresh_context, "cron", day_of_week="mon-fri", hour=8, minute=35)
    scheduler.add_job(_job_monitor_positions, "cron", day_of_week="mon-fri", hour="9-15", minute="*", second="0,30")
    scheduler.add_job(_job_scan_and_trade, "cron", day_of_week="mon-fri", hour="9-14", minute="5,35")
    scheduler.add_job(_job_scan_and_trade, "cron", day_of_week="mon-fri", hour=15, minute="5")
    scheduler.add_job(_job_daily_reports, "cron", day_of_week="mon-fri", hour=15, minute=45)
    scheduler.add_job(_job_prune_system_logs, "cron", hour=16, minute=0)
    scheduler.start()

    yield

    scheduler.shutdown(wait=False)


app = FastAPI(
    title="Toss Securities AI Auto-Trading API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(api_router)


@app.get("/health")
async def health():
    return {"status": "ok"}


def _extract_ws_token(ws: WebSocket) -> Tuple[Optional[str], Optional[str]]:
    """WebSocket 쿼리(token) 또는 Sec-WebSocket-Protocol 헤더에서 토큰과 수락할 subprotocol을 추출합니다."""
    query_token = ws.query_params.get("token")
    if query_token:
        return query_token, None

    proto_header = ws.headers.get("sec-websocket-protocol")
    if not proto_header:
        return None, None

    parts = [p.strip() for p in proto_header.split(",") if p.strip()]
    for part in parts:
        candidate = part
        if candidate.lower().startswith("bearer "):
            candidate = candidate[7:].strip()
        if is_valid_dashboard_token(candidate):
            return candidate, part
    return (parts[0] if parts else None), None


@app.websocket("/ws/live")
async def websocket_live(ws: WebSocket):
    expected_token = (settings.DASHBOARD_AUTH_TOKEN or "").strip()
    accepted_subprotocol: Optional[str] = None
    if expected_token:
        token, accepted_subprotocol = _extract_ws_token(ws)
        if not is_valid_dashboard_token(token):
            await ws.close(code=4401)
            return

    await ws.accept(subprotocol=accepted_subprotocol)
    try:
        while True:
            async with AsyncSessionLocal() as db:
                cfg_mode = "paper"
                from app.services.runtime_config import get_runtime_config
                cfg = await get_runtime_config(db)
                cfg_mode = cfg.get("trading_mode", "paper")
                bal = await trading_engine.get_broker(cfg_mode).get_balance(db)
                await ws.send_json({"type": "heartbeat", "mode": cfg_mode, "balance": bal})
            await asyncio.sleep(5)
    except WebSocketDisconnect:
        pass


# Serve built React SPA in production mode
FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"
if FRONTEND_DIST.exists():
    assets_dir = FRONTEND_DIST / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    @app.get("/{full_path:path}")
    async def serve_spa(full_path: str):
        if full_path.startswith("api/") or full_path.startswith("ws/"):
            raise HTTPException(status_code=404, detail="Not Found")
        target = FRONTEND_DIST / full_path
        if full_path and target.is_file():
            return FileResponse(target)
        return FileResponse(FRONTEND_DIST / "index.html")
