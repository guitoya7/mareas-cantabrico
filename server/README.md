# Backend Local — Mareas Cantábrico

Backend ligero en Python (**FastAPI + SQLite + APScheduler**) diseñado para ejecutarse en portátil y fusionar conectores meteo-marinos multi-fuente mediante un ensemble ponderado por horizonte temporal con calibración nowcasting usando boyas reales de Puertos del Estado.

## Requisitos

- Python 3.11+
- Opcional en Linux/macOS para conectores GRIB (`dwd_icon_eu`, `meteofrance`, `ecmwf_opendata`, `noaa_gfs`): librería del sistema `libeccodes0` (en Windows suele instalarse con `eccodes`).

## Guía rápida paso a paso

### 1. Configurar `.env`

Desde la raíz del repositorio:

```bash
cp server/.env.example server/.env
```

En PowerShell (Windows):

```powershell
Copy-Item server\.env.example server\.env
```

Variables principales en `server/.env`:

- **Fuentes gratuitas sin clave API:** `ihm_tides`, `meteogalicia` (THREDDS público si `METEOGALICIA_API_KEY` está vacío), `puertos_estado`, `dwd_icon_eu`, `ecmwf_opendata` y `noaa_gfs`.
- **Claves API gratuitas opcionales** (si se dejan vacías, el conector se omite limpiamente sin bloquear el resto):
  - `AEMET_API_KEY` (AEMET OpenData)
  - `COPERNICUS_USERNAME` y `COPERNICUS_PASSWORD` (Copernicus Marine IBI)
  - `METEOFRANCE_API_KEY` (Météo-France AROME/ARPEGE)
  - `METEOGALICIA_API_KEY` (MeteoSIX v5 opcional)
- **`CORS_ORIGINS`**: orígenes permitidos separados por comas (usa `*` en desarrollo, o la URL pública de tu web en Cloudflare en producción).

### 2. Arrancar el servidor en portátil

**Linux / macOS:**

```bash
./server/run_local.sh
```

**Windows (PowerShell):**

```powershell
.\server\run_local.ps1
```

Ambos scripts crean o activan `server/.venv`, instalan `server/requirements.txt` y lanzan `uvicorn server.main:app --host 0.0.0.0 --port 8000`.

También puedes pasar argumentos adicionales (por ejemplo `--reload` en desarrollo):

```bash
./server/run_local.sh --reload
```

O ejecutar manualmente tras activar el entorno virtual:

```bash
uvicorn server.main:app --host 0.0.0.0 --port 8000
```

Para poblar la caché inicial y comprobar la respuesta:

```bash
curl -X POST http://localhost:8000/api/refresh
curl -i http://localhost:8000/api/forecast/tapia
```

### 3. Exponerlo en HTTPS gratis con `cloudflared tunnel`

Instala `cloudflared` (por ejemplo `winget install Cloudflare.cloudflared` en Windows, `brew install cloudflared` en macOS, o desde las instrucciones oficiales de Cloudflare en Linux).

**Opción A — Túnel rápido temporal (sin dominio propio):**

```bash
cloudflared tunnel --url http://localhost:8000
```

Copia la URL `https://*.trycloudflare.com` que imprime en consola. Ten en cuenta que cambia cada vez que reinicias el comando.

**Opción B — Túnel persistente con dominio en Cloudflare (recomendado):**

```bash
cloudflared tunnel login
cloudflared tunnel create mareas-backend
cloudflared tunnel route dns mareas-backend api-mareas.tudominio.com
cloudflared tunnel run --url http://localhost:8000 mareas-backend
```

#### Caché HTTP y resiliencia si apagas el portátil

`GET /api/forecast/{spot_id}` devuelve la cabecera:

```text
Cache-Control: public, max-age=1800, stale-while-revalidate=21600
```

Esto indica a Cloudflare y a los navegadores que pueden servir datos frescos durante 30 minutos y seguir sirviendo la copia en caché hasta **6 horas** mientras intentan revalidar si el portátil está apagado o dormido. Con un dominio en Cloudflare, añade una **Cache Rule** para `/api/forecast/*` con *Eligible for cache* y respeto de las cabeceras de origen (`Edge TTL: Use cache-control header if present`) para activar esta resiliencia en el edge.

### 4. Activar `VITE_FORECAST_API_URL` en Cloudflare

1. En el panel de Cloudflare (**Workers & Pages → `mareas-cantabrico` → Settings → Build / Variables and Secrets**), define la variable de compilación:
   - `VITE_FORECAST_API_URL=https://api-mareas.tudominio.com` (o la URL `https://*.trycloudflare.com` sin barra final).
2. Vuelve a desplegar el frontend para que Vite inyecte la URL en el build.
3. En `server/.env`, ajusta `CORS_ORIGINS` con la URL exacta del frontend en Cloudflare (por ejemplo `https://mareas-cantabrico.tudominio.com`) y reinicia el servidor local.

## Endpoints

- `GET /api/health`: estado del servidor, SQLite (`dbReady`), conectores activos, última actualización y spots cacheados.
- `GET /api/forecast/{spot_id}`: devuelve la previsión cacheada en SQLite para cualquiera de los 8 spots válidos (`luarca`, `navia-frejulfe`, `tapia`, `ria-eo-castropol`, `ribadeo-catedrais`, `foz`, `burela`, `viveiro-covas`). Incluye `nowcastApplied`, `confidenceScore` (0–100) y `modelSpread` (`windSpreadKmh`, `waveSpreadM`, `modelsCount`) por día, además de la cabecera `Cache-Control: public, max-age=1800, stale-while-revalidate=21600`. Responde `404` si el `spot_id` no existe y `503` si todavía no hay previsión generada (sin cabecera pública de caché).
- `POST /api/refresh`: dispara manualmente la actualización de conectores, el ensemble ponderado por horizonte, el nowcasting con boyas reales y la purga de registros con más de 7 días (`VACUUM`).

## Tareas en segundo plano

APScheduler ejecuta automáticamente cada 3 horas (configurable mediante `REFRESH_INTERVAL_HOURS`) la actualización de previsiones y la purga de registros antiguos en `server/data/forecasts.db`.
