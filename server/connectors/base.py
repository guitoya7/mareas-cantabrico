"""Clase base abstracta para conectores de fuentes meteo-marinas."""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Any, Optional

from server.models import Spot

# Estructura normalizada devuelta por un conector:
# {
#   "source": str,
#   "fetchedAt": int,            # epoch ms
#   "horizonHours": int | None,  # alcance máximo de la fuente (ej. 48, 72, 168, 384)
#   "slots": dict[int, dict[str, Any]],  # mapa index (0..127) -> campos parciales o completos de ForecastSlot
#   "tideSamples": list[dict[str, Any]], # opcional
#   "tideExtremes": list[dict[str, Any]] # opcional
# }
ConnectorPayload = dict[str, Any]


class BaseConnector(ABC):
    """Contrato común que deben implementar todos los conectores externos."""

    name: str = "base"
    # Menor valor numérico = mayor prioridad al fusionar un mismo horizonte temporal
    priority: int = 100
    # Horizonte temporal máximo cubierto por la fuente en horas (None = sin límite)
    max_horizon_hours: Optional[int] = None

    @abstractmethod
    async def fetch_for_spot(self, spot: Spot) -> Optional[ConnectorPayload]:
        """Obtiene y normaliza datos para un spot concreto.

        Debe capturar errores de red/parsing y devolver `None` si falla
        para que el motor pueda continuar con el resto de fuentes.
        """
        raise NotImplementedError
