"""Aplicación FastAPI del backend local de Mareas Cantábrico."""

from __future__ import annotations

import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from dotenv import load_dotenv
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware

from server.db import get_cache_stats, init_db, is_db_ready
from server.engine import ForecastEngine
from server.spots import get_spot_by_id
from server.verification import get_model_scores

# Carga variables de entorno desde server/.env si existe
_SERVER_ENV = Path(__file__).resolve().parent / ".env"
load_dotenv(dotenv_path=_SERVER_ENV, override=False)

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("mareas.api")


def _parse_cors_origins() -> list[str]:
    raw = os.getenv("CORS_ORIGINS", "*").strip()
    if not raw or raw == "*":
        return ["*"]
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


REFRESH_INTERVAL_HOURS = int(os.getenv("REFRESH_INTERVAL_HOURS", "3"))
PURGE_RETENTION_DAYS = int(os.getenv("PURGE_RETENTION_DAYS", "7"))

engine = ForecastEngine()
scheduler = AsyncIOScheduler()


async def _scheduled_refresh_job() -> None:
    logger.info("Ejecutando actualización programada y purga (>%d días)...", PURGE_RETENTION_DAYS)
    result = await engine.refresh_all_spots(purge_days=PURGE_RETENTION_DAYS)
    logger.info(
        "Actualización programada finalizada: actualizados=%d, omitidos=%d",
        len(result["updatedSpots"]),
        len(result["skippedSpots"]),
    )


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    scheduler.add_job(
        _scheduled_refresh_job,
        trigger="interval",
        hours=REFRESH_INTERVAL_HOURS,
        id="refresh_and_purge_forecasts",
        replace_existing=True,
    )
    scheduler.start()
    logger.info(
        "Backend Mareas Cantábrico iniciado (scheduler cada %dh, conectores=%s)",
        REFRESH_INTERVAL_HOURS,
        engine.active_connector_names,
    )
    try:
        yield
    finally:
        if scheduler.running:
            scheduler.shutdown(wait=False)
        logger.info("Scheduler detenido correctamente.")


app = FastAPI(
    title="Mareas Cantábrico - Backend Multi-Fuente",
    version="0.1.0",
    lifespan=lifespan,
)

cors_origins = _parse_cors_origins()
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials="*" not in cors_origins,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/api/health")
async def health() -> dict[str, Any]:
    db_ok = is_db_ready()
    stats = get_cache_stats() if db_ok else {"lastUpdate": None, "spotsCached": 0}
    return {
        "status": "ok",
        "dbReady": db_ok,
        "activeConnectors": engine.active_connector_names,
        "lastUpdate": stats["lastUpdate"],
        "spotsCached": stats["spotsCached"],
    }


@app.get("/api/forecast/{spot_id}")
async def get_forecast(spot_id: str, response: Response) -> dict[str, Any]:
    spot = get_spot_by_id(spot_id)
    if spot is None:
        raise HTTPException(
            status_code=404,
            detail=f"Spot '{spot_id}' no válido.",
        )

    cached = engine.get_cached_forecast(spot.id)
    if cached is None:
        raise HTTPException(
            status_code=503,
            detail=f"No hay previsión almacenada todavía para '{spot.id}'.",
        )

    response.headers["Cache-Control"] = (
        "public, max-age=1800, stale-while-revalidate=21600"
    )
    return cached


@app.post("/api/refresh")
async def refresh_forecasts() -> dict[str, Any]:
    return await engine.refresh_all_spots(purge_days=PURGE_RETENTION_DAYS)


@app.get("/api/model-scores")
async def model_scores(
    days: int = Query(default=14, ge=7, le=90),
) -> dict[str, Any]:
    return get_model_scores(days=days)
