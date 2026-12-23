# 移除 claude-hub。信件紀錄與設定預設保留；加 -All 連資料一起刪。
param([switch]$All)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }
$HubHome = Join-Path $env:USERPROFILE '.claude-hub'
$Exe = Join-Path $HubHome 'venv\Scripts\claude-hub.exe'
if (Test-Path $Exe) {
    & $Exe stop
    if ($LASTEXITCODE -ne 0) { throw '背景程式停不下來。登出 Windows 再登入後重跑' }
    & $Exe uninstall-hooks
    if ($LASTEXITCODE -ne 0) { throw 'hook 沒有移除成功（看上面的訊息），先處理完再重跑' }
    & $Exe slack logout
}
$Link = Join-Path ([Environment]::GetFolderPath('Startup')) 'claude-hub.lnk'
if (Test-Path $Link) { Remove-Item $Link }
$Mod = Join-Path $HubHome 'usage-mod'
if ([Environment]::GetEnvironmentVariable('CLAUDE_CODE_PLUGIN_DIRS', 'User') -eq $Mod) {
    [Environment]::SetEnvironmentVariable('CLAUDE_CODE_PLUGIN_DIRS', $null, 'User')
}
Start-Sleep -Seconds 1
foreach ($d in @('venv', 'usage-mod')) {
    $p = Join-Path $HubHome $d
    if (Test-Path $p) { Remove-Item $p -Recurse -Force }
}
if ($All) {
    $answer = Read-Host "會刪掉 $HubHome 裡的所有信件紀錄與設定，無法復原。輸入 yes 繼續"
    if ($answer -eq 'yes') { Remove-Item $HubHome -Recurse -Force; Write-Host '已全部刪除' }
} else {
    Write-Host "已移除程式。設定與信件紀錄還在 $HubHome"
}
