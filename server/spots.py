"""Definición de los 8 spots replicados exactamente desde src/data/spots.ts."""

from typing import Optional

from server.models import Spot

SPOTS: list[Spot] = [
    Spot(
        id="luarca",
        name="Luarca",
        region="Asturias",
        lat=43.552,
        lon=-6.535,
        coords="43.55° N · 6.54° W",
        orientation="N / NW",
        exposedAngles=(315, 25),
        shelterFactor=0.58,
        swellExposure=0.88,
        windExposure=0.94,
        tideOffsetMin=-12,
        tideScale=1.0,
        seed=11,
        aemet_ine="33074",
        aemet_cap_area="63",
        aemet_coastal_zone="litoral_occidental_asturiano",
    ),
    Spot(
        id="navia-frejulfe",
        name="Navia / Frejulfe",
        region="Asturias",
        lat=43.568,
        lon=-6.678,
        coords="43.57° N · 6.68° W",
        orientation="NW abierto",
        exposedAngles=(285, 20),
        shelterFactor=0.72,
        swellExposure=1.06,
        windExposure=1.02,
        tideOffsetMin=-8,
        tideScale=1.01,
        seed=23,
        aemet_ine="33041",
        aemet_cap_area="63",
        aemet_coastal_zone="litoral_occidental_asturiano",
    ),
    Spot(
        id="tapia",
        name="Tapia de Casariego",
        region="Asturias",
        lat=43.576,
        lon=-6.944,
        coords="43.58° N · 6.94° W",
        orientation="NW / W",
        exposedAngles=(275, 15),
        shelterFactor=0.75,
        swellExposure=1.12,
        windExposure=1.05,
        tideOffsetMin=-3,
        tideScale=1.02,
        seed=37,
        aemet_ine="33070",
        aemet_cap_area="63",
        aemet_coastal_zone="litoral_occidental_asturiano",
    ),
    Spot(
        id="ria-eo-castropol",
        name="Ría del Eo / Castropol",
        region="Asturias / Galicia",
        lat=43.558,
        lon=-7.028,
        coords="43.56° N · 7.03° W",
        orientation="Ría protegida",
        exposedAngles=(345, 20),
        shelterFactor=0.38,
        swellExposure=0.42,
        windExposure=0.78,
        tideOffsetMin=4,
        tideScale=1.04,
        seed=53,
        aemet_ine="33017",
        aemet_cap_area="63",
        aemet_coastal_zone="litoral_occidental_asturiano",
    ),
    Spot(
        id="ribadeo-catedrais",
        name="Ribadeo / As Catedrais",
        region="Galicia",
        lat=43.561,
        lon=-7.157,
        coords="43.56° N · 7.16° W",
        orientation="N / NW expuesto",
        exposedAngles=(295, 35),
        shelterFactor=0.7,
        swellExposure=1.04,
        windExposure=1.04,
        tideOffsetMin=0,
        tideScale=1.02,
        seed=67,
        aemet_ine="27051",
        aemet_cap_area="71",
        aemet_coastal_zone="a_marina_lugo",
    ),
    Spot(
        id="foz",
        name="Foz",
        region="Galicia",
        lat=43.578,
        lon=-7.253,
        coords="43.58° N · 7.25° W",
        orientation="N / NE",
        exposedAngles=(325, 45),
        shelterFactor=0.54,
        swellExposure=0.84,
        windExposure=0.92,
        tideOffsetMin=5,
        tideScale=1.01,
        seed=79,
        aemet_ine="27019",
        aemet_cap_area="71",
        aemet_coastal_zone="a_marina_lugo",
    ),
    Spot(
        id="burela",
        name="Burela",
        region="Galicia",
        lat=43.668,
        lon=-7.356,
        coords="43.67° N · 7.36° W",
        orientation="NE / NW",
        exposedAngles=(305, 65),
        shelterFactor=0.62,
        swellExposure=0.96,
        windExposure=1.08,
        tideOffsetMin=9,
        tideScale=0.99,
        seed=97,
        aemet_ine="27902",
        aemet_cap_area="71",
        aemet_coastal_zone="a_marina_lugo",
    ),
    Spot(
        id="viveiro-covas",
        name="Viveiro / Covas",
        region="Galicia",
        lat=43.688,
        lon=-7.602,
        coords="43.69° N · 7.60° W",
        orientation="Ría N",
        exposedAngles=(340, 25),
        shelterFactor=0.44,
        swellExposure=0.58,
        windExposure=0.82,
        tideOffsetMin=14,
        tideScale=0.98,
        seed=113,
        aemet_ine="27066",
        aemet_cap_area="71",
        aemet_coastal_zone="a_marina_lugo",
    ),
]

SPOTS_BY_ID: dict[str, Spot] = {spot.id: spot for spot in SPOTS}

# Estaciones de referencia de Puertos del Estado (Portus)
REDEXT_BUOYS: dict[str, dict[str, object]] = {
    "cabo-penas": {
        "id": 2242,
        "name": "Boya de Cabo de Peñas",
        "lat": 43.75,
        "lon": -6.18,
    },
    "estaca-bares": {
        "id": 2244,
        "name": "Boya de Estaca de Bares",
        "lat": 44.12,
        "lon": -7.68,
    },
}

REDMAR_GAUGES: dict[str, dict[str, object]] = {
    "gijon": {
        "id": 3108,
        "name": "Mareógrafo de Gijón 2",
        "lat": 43.55803,
        "lon": -5.69835,
    },
    "a-coruna": {
        "id": 3219,
        "name": "Mareógrafo de A Coruña 2",
        "lat": 43.35727,
        "lon": -8.38938,
    },
}

# Asociación de cada spot con boya principal/secundaria, mareógrafo REDMAR y punto SIMAR/WANA cercano
SPOT_PUERTOS_REFS: dict[str, dict[str, object]] = {
    "luarca": {
        "primaryBuoy": "cabo-penas",
        "secondaryBuoy": "estaca-bares",
        "tideGauge": "gijon",
        "simarPointId": 3071038,
    },
    "navia-frejulfe": {
        "primaryBuoy": "cabo-penas",
        "secondaryBuoy": "estaca-bares",
        "tideGauge": "gijon",
        "simarPointId": 3068038,
    },
    "tapia": {
        "primaryBuoy": "cabo-penas",
        "secondaryBuoy": "estaca-bares",
        "tideGauge": "gijon",
        "simarPointId": 3060038,
    },
    "ria-eo-castropol": {
        "primaryBuoy": "estaca-bares",
        "secondaryBuoy": "cabo-penas",
        "tideGauge": "gijon",
        "simarPointId": 3059038,
    },
    "ribadeo-catedrais": {
        "primaryBuoy": "estaca-bares",
        "secondaryBuoy": "cabo-penas",
        "tideGauge": "a-coruna",
        "simarPointId": 3056038,
    },
    "foz": {
        "primaryBuoy": "estaca-bares",
        "secondaryBuoy": "cabo-penas",
        "tideGauge": "a-coruna",
        "simarPointId": 3054038,
    },
    "burela": {
        "primaryBuoy": "estaca-bares",
        "secondaryBuoy": "cabo-penas",
        "tideGauge": "a-coruna",
        "simarPointId": 3052040,
    },
    "viveiro-covas": {
        "primaryBuoy": "estaca-bares",
        "secondaryBuoy": "cabo-penas",
        "tideGauge": "a-coruna",
        "simarPointId": 3046041,
    },
}


def get_spot_by_id(spot_id: str) -> Optional[Spot]:
    """Devuelve el spot correspondiente o None si el identificador no es válido."""
    return SPOTS_BY_ID.get(spot_id)


def get_spot_puertos_refs(spot_id: str) -> Optional[dict[str, object]]:
    """Devuelve las referencias de boyas REDEXT, mareógrafo REDMAR y punto SIMAR de un spot."""
    return SPOT_PUERTOS_REFS.get(spot_id)
