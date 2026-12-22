$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$python = Join-Path $root ".venv\Scripts\python.exe"

if (-not (Test-Path $python)) {
    throw "Missing .venv. Follow the Quick start in README.md to create it first."
}

Push-Location $root
try {
    & $python -m shorts_factory serve @args
} finally {
    Pop-Location
}
