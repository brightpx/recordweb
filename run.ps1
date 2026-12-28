Set-Location $PSScriptRoot
Start-Job -ScriptBlock { Start-Sleep 2; Start-Process "http://127.0.0.1:8765" } | Out-Null
& .venv\Scripts\python.exe -m recordweb serve
