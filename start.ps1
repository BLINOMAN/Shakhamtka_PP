param([int]$Port = 8091)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$agentPython = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (!(Test-Path -LiteralPath $agentPython)) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw 'Failed to create virtual environment' }
}
& $agentPython -c 'import fastapi, uvicorn, httpx, pydantic, pypdf, pdfplumber, pypdfium2, pytesseract, dotenv' 2>$null
if ($LASTEXITCODE -ne 0) {
    & $agentPython -m pip install -r requirements.lock.txt
    if ($LASTEXITCODE -ne 0) { throw 'Failed to install dependencies' }
}
& $agentPython -m uvicorn checklist_agent.api:app --host 127.0.0.1 --port $Port --workers 1
