"""Capa de persistencia SQLite para observaciones y previsiones cacheadas."""

from __future__ import annotations

import json
import os
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "data" / "forecasts.db"


def get_db_path() -> Path:
    """Devuelve la ruta al fichero SQLite (configurable mediante DB_PATH)."""
    env_path = os.getenv("DB_PATH")
    if env_path:
        return Path(env_path).expanduser().resolve()
    return DEFAULT_DB_PATH


def get_connection(db_path: Optional[Path] = None) -> sqlite3.Connection:
    """Abre una conexión SQLite asegurando que el directorio padre existe."""
    path = db_path or get_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


def init_db(db_path: Optional[Path] = None) -> None:
    """Inicializa el esquema SQLite si aún no existe."""
    conn = get_connection(db_path)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS raw_observations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source TEXT NOT NULL,
                spot_id TEXT NOT NULL,
                fetched_at INTEGER NOT NULL,
                valid_time TEXT NOT NULL,
                payload_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_raw_obs_spot_source_time
                ON raw_observations (spot_id, source, valid_time);

            CREATE INDEX IF NOT EXISTS idx_raw_obs_fetched_at
                ON raw_observations (fetched_at);

            CREATE TABLE IF NOT EXISTS spot_forecasts (
                spot_id TEXT PRIMARY KEY,
                generated_at INTEGER NOT NULL,
                sources_json TEXT NOT NULL,
                forecast_json TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_spot_forecasts_generated_at
                ON spot_forecasts (generated_at);

            CREATE TABLE IF NOT EXISTS model_verification (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                verified_at TEXT NOT NULL,
                spot_id TEXT NOT NULL,
                model_source TEXT NOT NULL,
                horizon_hours INTEGER NOT NULL,
                metric TEXT NOT NULL,
                predicted_value REAL NOT NULL,
                observed_value REAL NOT NULL,
                error_signed REAL NOT NULL,
                error_abs REAL NOT NULL,
                UNIQUE (verified_at, spot_id, model_source, horizon_hours, metric)
            );

            CREATE INDEX IF NOT EXISTS idx_model_verif_source_metric_time
                ON model_verification (model_source, metric, verified_at);
            """
        )
        conn.commit()
    finally:
        conn.close()


def is_db_ready(db_path: Optional[Path] = None) -> bool:
    """Comprueba que la base de datos responde y contiene las tablas esperadas."""
    try:
        conn = get_connection(db_path)
        try:
            rows = conn.execute(
                """
                SELECT name FROM sqlite_master
                WHERE type = 'table'
                  AND name IN ('raw_observations', 'spot_forecasts', 'model_verification')
                """
            ).fetchall()
            return len(rows) == 3
        finally:
            conn.close()
    except sqlite3.Error:
        return False


def save_raw_observation(
    source: str,
    spot_id: str,
    fetched_at: int,
    valid_time: str,
    payload: Any,
    db_path: Optional[Path] = None,
) -> None:
    """Guarda una observación cruda normalizada procedente de un conector."""
    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO raw_observations (source, spot_id, fetched_at, valid_time, payload_json)
            VALUES (?, ?, ?, ?, ?)
            """,
            (source, spot_id, fetched_at, valid_time, json.dumps(payload, ensure_ascii=False)),
        )
        conn.commit()
    finally:
        conn.close()


def get_latest_raw_observation(
    source: str,
    spot_id: str,
    valid_time: str,
    *,
    max_age_ms: Optional[int] = None,
    now_ms: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Optional[dict[str, Any]]:
    """Recupera la última observación cruda para (source, spot_id, valid_time) si no ha expirado."""
    try:
        conn = get_connection(db_path)
        try:
            row = conn.execute(
                """
                SELECT fetched_at, payload_json
                FROM raw_observations
                WHERE source = ? AND spot_id = ? AND valid_time = ?
                ORDER BY fetched_at DESC, id DESC
                LIMIT 1
                """,
                (source, spot_id, valid_time),
            ).fetchone()
            if row is None:
                return None
            fetched_at = int(row["fetched_at"])
            if max_age_ms is not None:
                ref_now = int(time.time() * 1000) if now_ms is None else now_ms
                if (ref_now - fetched_at) >= max_age_ms:
                    return None
            payload = json.loads(row["payload_json"])
            return {"fetchedAt": fetched_at, "payload": payload}
        finally:
            conn.close()
    except (sqlite3.Error, ValueError, TypeError):
        return None


def save_spot_forecast(
    spot_id: str,
    generated_at: int,
    sources: list[str],
    forecast_data: dict[str, Any],
    db_path: Optional[Path] = None,
) -> None:
    """Inserta o actualiza la previsión ensamblada de un spot."""
    conn = get_connection(db_path)
    try:
        conn.execute(
            """
            INSERT INTO spot_forecasts (spot_id, generated_at, sources_json, forecast_json)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(spot_id) DO UPDATE SET
                generated_at = excluded.generated_at,
                sources_json = excluded.sources_json,
                forecast_json = excluded.forecast_json
            """,
            (
                spot_id,
                generated_at,
                json.dumps(sources, ensure_ascii=False),
                json.dumps(forecast_data, ensure_ascii=False),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def get_spot_forecast(spot_id: str, db_path: Optional[Path] = None) -> Optional[dict[str, Any]]:
    """Recupera la previsión JSON cacheada para un spot, o None si no existe."""
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            "SELECT forecast_json FROM spot_forecasts WHERE spot_id = ?",
            (spot_id,),
        ).fetchone()
        if row is None:
            return None
        return json.loads(row["forecast_json"])
    finally:
        conn.close()


def get_cache_stats(db_path: Optional[Path] = None) -> dict[str, Any]:
    """Devuelve estadísticas básicas de la caché (última actualización y spots cacheados)."""
    conn = get_connection(db_path)
    try:
        row = conn.execute(
            """
            SELECT
                COUNT(*) AS spots_cached,
                MAX(generated_at) AS last_update
            FROM spot_forecasts
            """
        ).fetchone()
        return {
            "spotsCached": int(row["spots_cached"]) if row and row["spots_cached"] else 0,
            "lastUpdate": int(row["last_update"]) if row and row["last_update"] is not None else None,
        }
    finally:
        conn.close()


def purge_old_data(
    days: int = 7,
    db_path: Optional[Path] = None,
    verification_retention_days: int = 365,
) -> dict[str, int]:
    """Borra registros efímeros (> `days` días) dejando intacta `model_verification` (retención 365 días)."""
    now_s = time.time()
    cutoff_ms = int((now_s - days * 86400) * 1000)
    conn = get_connection(db_path)
    try:
        obs_cursor = conn.execute(
            "DELETE FROM raw_observations WHERE fetched_at < ?",
            (cutoff_ms,),
        )
        forecast_cursor = conn.execute(
            "DELETE FROM spot_forecasts WHERE generated_at < ?",
            (cutoff_ms,),
        )
        deleted_obs = obs_cursor.rowcount
        deleted_forecasts = forecast_cursor.rowcount

        # model_verification queda explícitamente excluida de la purga de 7 días
        deleted_verifications = 0
        if verification_retention_days > 0:
            verif_cutoff_iso = datetime.fromtimestamp(
                now_s - verification_retention_days * 86400,
                tz=timezone.utc,
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            verif_cursor = conn.execute(
                "DELETE FROM model_verification WHERE verified_at < ?",
                (verif_cutoff_iso,),
            )
            deleted_verifications = verif_cursor.rowcount

        conn.commit()

        # VACUUM debe ejecutarse fuera de cualquier transacción activa
        conn.isolation_level = None
        conn.execute("VACUUM;")
        return {
            "deletedRawObservations": deleted_obs,
            "deletedSpotForecasts": deleted_forecasts,
            "deletedModelVerifications": deleted_verifications,
        }
    finally:
        conn.close()
