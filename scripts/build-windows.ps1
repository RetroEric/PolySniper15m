$ErrorActionPreference = "Stop"
$PSNativeCommandUseErrorActionPreference = $true

if (-not $IsWindows) {
    throw "Run this build on Windows with PowerShell 7."
}

Push-Location (Join-Path $PSScriptRoot "..")
try {
    npm ci
    npm run build
    $frontend = Join-Path $PWD "dist"
    uv run --locked --python 3.11 --group windows-build pyinstaller `
        --noconfirm --onefile --name PolySniper15m --paths . `
        --specpath build/windows --workpath build/windows/temp --distpath build/windows/output `
        --add-data "$frontend;dist" --collect-data exchange_calendars --collect-data tzdata `
        --collect-submodules uvicorn.loops --collect-submodules uvicorn.protocols --collect-submodules uvicorn.lifespan `
        scripts/windows-desktop.py
}
finally {
    Pop-Location
}
