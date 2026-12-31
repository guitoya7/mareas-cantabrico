#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
VENV_DIR="${SCRIPT_DIR}/.venv"

cd "${REPO_ROOT}"

if [ ! -d "${VENV_DIR}" ]; then
  echo "Creando entorno virtual en ${VENV_DIR}..."
  python3 -m venv "${VENV_DIR}"
fi

# shellcheck source=/dev/null
source "${VENV_DIR}/bin/activate"

echo "Instalando dependencias de server/requirements.txt..."
python -m pip install -r "${SCRIPT_DIR}/requirements.txt"

if [ ! -f "${SCRIPT_DIR}/.env" ]; then
  echo "Aviso: no existe server/.env. Copia server/.env.example a server/.env si quieres configurar API keys opcionales o CORS_ORIGINS."
fi

echo "Arrancando backend Mareas Cantábrico en http://0.0.0.0:8000 ..."
exec uvicorn server.main:app --host 0.0.0.0 --port 8000 "$@"
