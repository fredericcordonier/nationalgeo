# Creates a local virtual environment in .venv and installs the dependencies.
# Usage:  powershell -ExecutionPolicy Bypass -File .\setup_venv.ps1 [-Python <launcher-or-path>]
param(
    [string]$Python = "py"
)

$ErrorActionPreference = "Stop"
Set-Location -Path $PSScriptRoot

if (-not (Test-Path ".venv\Scripts\python.exe")) {
    Write-Host "Creating virtual environment in .venv ..."
    & $Python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw "venv creation failed" }
}

& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements.txt
if ($LASTEXITCODE -ne 0) { throw "dependency installation failed" }

Write-Host ""
Write-Host "Done. Activate with:  .\.venv\Scripts\Activate.ps1"
Write-Host "Run viewer with:      .\.venv\Scripts\python.exe ngviewer.py"
