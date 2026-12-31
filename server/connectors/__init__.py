"""Conectores de datos externos para el motor de Mareas Cantábrico."""

from server.connectors.aemet import AemetConnector
from server.connectors.base import BaseConnector, ConnectorPayload
from server.connectors.copernicus_ibi import CopernicusIbiConnector
from server.connectors.dwd_icon_eu import DwdIconEuConnector
from server.connectors.ecmwf_opendata import EcmwfOpenDataConnector
from server.connectors.ihm_tides import IhmTidesConnector
from server.connectors.meteofrance import MeteoFranceConnector
from server.connectors.meteogalicia import MeteoGaliciaConnector
from server.connectors.noaa_gfs import NoaaGfsConnector
from server.connectors.puertos_estado import PuertosEstadoConnector

__all__ = [
    "AemetConnector",
    "BaseConnector",
    "ConnectorPayload",
    "CopernicusIbiConnector",
    "DwdIconEuConnector",
    "EcmwfOpenDataConnector",
    "IhmTidesConnector",
    "MeteoFranceConnector",
    "MeteoGaliciaConnector",
    "NoaaGfsConnector",
    "PuertosEstadoConnector",
]
