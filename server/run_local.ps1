$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = Split-Path -Parent $ScriptDir
$VenvDir = Join-Path $ScriptDir ".venv"
$VenvPython = Join-Path $VenvDir "Scripts\python.exe"
$ActivateScript = Join-Path $VenvDir "Scripts\Activate.ps1"

Set-Location $RepoRoot

if (-not (Test-Path $VenvPython)) {
    Write-Host "Creando entorno virtual en $VenvDir..."
    if (Get-Command py -ErrorAction SilentlyContinue) {
        & py -3 -m venv $VenvDir
    } else {
        & python -m venv $VenvDir
    }
}

. $ActivateScript

Write-Host "Instalando dependencias de server\requirements.txt..."
& $VenvPython -m pip install -r (Join-Path $ScriptDir "requirements.txt")

$EnvFile = Join-Path $ScriptDir ".env"
if (-not (Test-Path $EnvFile)) {
    Write-Host "Aviso: no existe server\.env. Copia server\.env.example a server\.env si quieres configurar API keys opcionales o CORS_ORIGINS." -ForegroundColor Yellow
}

Write-Host "Arrancando backend Mareas Cantábrico en http://0.0.0.0:8000 ..."
& $VenvPython -m uvicorn server.main:app --host 0.0.0.0 --port 8000 @args
