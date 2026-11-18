$ErrorActionPreference = 'Stop'
$agentPidFile = Join-Path $PSScriptRoot 'validation\server-process.json'
if (!(Test-Path -LiteralPath $agentPidFile)) {
    Write-Output 'Для foreground-запуска используйте Ctrl+C в окне start.ps1.'
    return
}
$agentRecord = Get-Content -LiteralPath $agentPidFile -Raw | ConvertFrom-Json
$agentProcessId = [int]$agentRecord.id
$agentProcess = Get-Process -Id $agentProcessId -ErrorAction SilentlyContinue
$agentExpectedExecutable = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if ($agentProcess -and $agentProcess.Path -eq $agentExpectedExecutable -and $agentProcess.StartTime.ToUniversalTime().Ticks.ToString() -eq $agentRecord.startTicks) {
    # Stop this verified venv launcher and its child interpreter; no WMI required.
    & "$env:WINDIR\System32\taskkill.exe" /PID $agentProcessId /T /F
    if ($LASTEXITCODE -ne 0) { throw 'Не удалось остановить фоновый процесс.' }
    Write-Output 'Фоновый экземпляр приложения остановлен. Данные сохранены.'
} elseif ($agentProcess) {
    throw 'PID принадлежит другому процессу. Он не был остановлен.'
} else {
    Write-Output 'Фоновый экземпляр уже остановлен.'
}
