# 看板 + 纸面驱动 的守护启动脚本（供计划任务/服务调用）
# 进程退出即重启，日志追加到 data/logs/server.log
$ErrorActionPreference = "Continue"

$root = "d:\Quanty"
$log = Join-Path $root "data\logs\server.log"
$py = Join-Path $root ".venv\Scripts\python.exe"

New-Item -ItemType Directory -Force -Path (Split-Path $log) | Out-Null
Set-Location $root
$env:PYTHONPATH = $root

while ($true) {
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    "[$ts] start uvicorn :8600" | Out-File -FilePath $log -Append -Encoding utf8
    & $py -m uvicorn src.web.app:app --host 127.0.0.1 --port 8600 2>&1 | Out-File -FilePath $log -Append -Encoding utf8
    $code = $LASTEXITCODE
    $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
    "[$ts] exited code=$code, restart in 5s" | Out-File -FilePath $log -Append -Encoding utf8
    Start-Sleep -Seconds 5
}
