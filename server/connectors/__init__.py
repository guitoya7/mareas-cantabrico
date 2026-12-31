"""Conectores de datos externos para el motor de Mareas Cantábrico."""

from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.meteogalicia import MeteoGaliciaConnector
from server.connectors.puertos_estado import PuertosEstadoConnector

__all__ = [
    "BaseConnector",
    "ConnectorPayload",
    "MeteoGaliciaConnector",
    "PuertosEstadoConnector",
]
