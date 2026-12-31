"""Motor ensamblador multi-fuente preparado para fusionar conectores por horizonte temporal."""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from server.connectors.base import BaseConnector, ConnectorPayload
from server.db import (
    get_spot_forecast,
    purge_old_data,
    save_raw_observation,
    save_spot_forecast,
)
from server.models import Spot, SpotForecast
from server.spots import SPOTS

logger = logging.getLogger("mareas.engine")

TOTAL_SLOTS = 128  # 16 días * 8 tramos de 3h (índices 0..127)
SLOT_STEP_HOURS = 3


class ForecastEngine:
    """Orquesta la consulta de conectores y la fusión por horizonte temporal."""

    def __init__(self, connectors: Optional[list[BaseConnector]] = None) -> None:
        self._connectors: list[BaseConnector] = sorted(
            connectors or [],
            key=lambda c: c.priority,
        )

    @property
    def connectors(self) -> list[BaseConnector]:
        return list(self._connectors)

    @property
    def active_connector_names(self) -> list[str]:
        return [connector.name for connector in self._connectors]

    def register_connector(self, connector: BaseConnector) -> None:
        """Registra un conector nuevo manteniendo el orden por prioridad."""
        self._connectors.append(connector)
        self._connectors.sort(key=lambda c: c.priority)

    async def _fetch_from_connector(
        self,
        connector: BaseConnector,
        spot: Spot,
    ) -> tuple[BaseConnector, Optional[ConnectorPayload]]:
        try:
            payload = await connector.fetch_for_spot(spot)
            return connector, payload
        except Exception:
            logger.exception(
                "Error consultando conector '%s' para spot '%s'",
                connector.name,
                spot.id,
            )
            return connector, None

    def _merge_payloads_by_horizon(
        self,
        spot: Spot,
        results: list[tuple[BaseConnector, ConnectorPayload]],
        generated_at_ms: int,
    ) -> Optional[SpotForecast]:
        """Fusiona payloads de múltiples conectores priorizando por horizonte temporal.

        Los conectores se evalúan de mayor a menor prioridad (menor `priority` primero).
        Para cada tramo horario `0..127`, cada conector solo aporta datos si el tramo
        entra dentro de su `max_horizon_hours` y rellena únicamente los campos que
        todavía no haya cubierto una fuente de mayor prioridad.
        """
        merged_slots_by_index: dict[int, dict[str, Any]] = {}
        sources_used: list[str] = []
        tide_samples: list[dict[str, Any]] = []
        tide_extremes: list[dict[str, Any]] = []
        days_summary: list[dict[str, Any]] = []

        for connector, payload in results:
            raw_slots = payload.get("slots") or {}
            horizon_limit = payload.get("horizonHours", connector.max_horizon_hours)
            contributed = False

            for slot_index in range(TOTAL_SLOTS):
                hours_from_start = slot_index * SLOT_STEP_HOURS
                if horizon_limit is not None and hours_from_start > horizon_limit:
                    continue

                slot_data = raw_slots.get(slot_index) or raw_slots.get(str(slot_index))
                if not isinstance(slot_data, dict):
                    continue

                target = merged_slots_by_index.setdefault(slot_index, {})
                for key, value in slot_data.items():
                    if value is not None and key not in target:
                        target[key] = value
                        contributed = True

            if not tide_samples and payload.get("tideSamples"):
                tide_samples = payload["tideSamples"]
                contributed = True

            if not tide_extremes and payload.get("tideExtremes"):
                tide_extremes = payload["tideExtremes"]
                contributed = True

            if not days_summary and payload.get("days"):
                days_summary = payload["days"]

            if contributed and connector.name not in sources_used:
                sources_used.append(connector.name)

        if not merged_slots_by_index:
            return None

        ordered_slots = [
            merged_slots_by_index[idx]
            for idx in sorted(merged_slots_by_index.keys())
        ]

        generated_iso = datetime.fromtimestamp(
            generated_at_ms / 1000,
            tz=timezone.utc,
        ).isoformat()

        forecast = SpotForecast.model_validate(
            {
                "spot": spot.model_dump(),
                "generatedAt": generated_iso,
                "fetchedAt": generated_at_ms,
                "source": "live",
                "days": days_summary,
                "slots": ordered_slots,
                "tideSamples": tide_samples,
                "tideExtremes": tide_extremes,
                "sourcesUsed": sources_used,
                "serverGeneratedAt": generated_at_ms,
            }
        )
        return forecast

    async def refresh_spot(self, spot: Spot) -> Optional[SpotForecast]:
        """Consulta todos los conectores activos para un spot y persiste el resultado."""
        if not self._connectors:
            return None

        now_ms = int(time.time() * 1000)
        valid_time_iso = datetime.fromtimestamp(
            now_ms / 1000,
            tz=timezone.utc,
        ).isoformat()

        fetched = await asyncio.gather(
            *(self._fetch_from_connector(connector, spot) for connector in self._connectors)
        )

        valid_results: list[tuple[BaseConnector, ConnectorPayload]] = []
        for connector, payload in fetched:
            if payload is None:
                continue
            save_raw_observation(
                source=connector.name,
                spot_id=spot.id,
                fetched_at=now_ms,
                valid_time=str(payload.get("validTime") or valid_time_iso),
                payload=payload,
            )
            valid_results.append((connector, payload))

        if not valid_results:
            return None

        forecast = self._merge_payloads_by_horizon(spot, valid_results, now_ms)
        if forecast is None:
            return None

        save_spot_forecast(
            spot_id=spot.id,
            generated_at=now_ms,
            sources=forecast.sourcesUsed or [],
            forecast_data=forecast.model_dump(),
        )
        return forecast

    async def refresh_all_spots(self, purge_days: int = 7) -> dict[str, Any]:
        """Actualiza todos los spots configurados y purga registros antiguos."""
        updated_spots: list[str] = []
        skipped_spots: list[str] = []

        for spot in SPOTS:
            forecast = await self.refresh_spot(spot)
            if forecast is not None:
                updated_spots.append(spot.id)
            else:
                skipped_spots.append(spot.id)

        purge_result = purge_old_data(days=purge_days)
        return {
            "status": "ok",
            "activeConnectors": self.active_connector_names,
            "updatedSpots": updated_spots,
            "skippedSpots": skipped_spots,
            "purge": purge_result,
            "timestamp": int(time.time() * 1000),
        }

    def get_cached_forecast(self, spot_id: str) -> Optional[dict[str, Any]]:
        """Lee la previsión cacheada en SQLite para un spot."""
        return get_spot_forecast(spot_id)
