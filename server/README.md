# Backend Local — Mareas Cantábrico

Backend ligero en Python (**FastAPI + SQLite + APScheduler**) preparado para ejecutarse en portátil y recibir conectores meteo-marinos multi-fuente en fases posteriores.

## Requisitos

- Python 3.11+

## Instalación

Desde la raíz del repositorio:

```bash
python3 -m venv server/.venv
source server/.venv/bin/activate
pip install -r server/requirements.txt
cp server/.env.example server/.env
```

## Arranque

Ejecutar desde la raíz del repositorio:

```bash
uvicorn server.main:app --host 0.0.0.0 --port 8000
```

En desarrollo con recarga automática:

```bash
uvicorn server.main:app --host 0.0.0.0 --port 8000 --reload
```

## Endpoints

- `GET /api/health`: estado del servidor, SQLite (`dbReady`), conectores activos, última actualización y spots cacheados.
- `GET /api/forecast/{spot_id}`: devuelve la previsión cacheada en SQLite para cualquiera de los 8 spots válidos (`luarca`, `navia-frejulfe`, `tapia`, `ria-eo-castropol`, `ribadeo-catedrais`, `foz`, `burela`, `viveiro-covas`). Responde `404` si el `spot_id` no existe y `503` si todavía no hay previsión generada.
- `POST /api/refresh`: dispara manualmente la actualización de conectores y la purga de registros con más de 7 días (`VACUUM`).

## Tareas en segundo plano

APScheduler ejecuta automáticamente cada 3 horas (configurable mediante `REFRESH_INTERVAL_HOURS`) la actualización de previsiones y la purga de registros antiguos en `server/data/forecasts.db`.
