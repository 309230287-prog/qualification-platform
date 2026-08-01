@echo off
setlocal
set "QUALIFICATION_PLATFORM_ROOT=%~dp0"
powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -Command "$projectRoot=$env:QUALIFICATION_PLATFORM_ROOT.TrimEnd('\'); $runtimeDirectory=Join-Path $projectRoot 'runtime'; $stdout=Join-Path $runtimeDirectory 'launcher.stdout.log'; $stderr=Join-Path $runtimeDirectory 'launcher.stderr.log'; New-Item -ItemType Directory -Force -Path $runtimeDirectory | Out-Null; $uv=Get-Command uv -ErrorAction SilentlyContinue; if($uv){$file=$uv.Source; $arguments=@('run','python','-m','app.launcher')} else {$python=Get-Command python -ErrorAction Stop; $file=$python.Source; $arguments=@('-m','app.launcher')}; Start-Process -FilePath $file -ArgumentList $arguments -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr"
endlocal
