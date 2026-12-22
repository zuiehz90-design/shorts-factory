$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$dashboard = Join-Path $root "dashboard"

if (-not (Test-Path (Join-Path $dashboard "node_modules"))) {
    throw "Dashboard dependencies are missing. Run 'npm install' inside dashboard first."
}

Push-Location $dashboard
try {
    npm run dev -- @args
} finally {
    Pop-Location
}
