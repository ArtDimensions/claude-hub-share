# claude-hub 安裝／更新。可以重複執行：設定與信件紀錄都會保留。
#   powershell -ExecutionPolicy Bypass -File .\install.ps1
#   加 -UsageMod：另外裝外掛：用量快滿時自動擋 Slack，以及有人 @ 時自動叫醒沒開的 session（裝過的話，之後更新會自動一起換）
param([switch]$UsageMod)
$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch { }   # 沒有主控台視窗時（例如由 Claude 執行）會失敗，不影響安裝
$Here = Split-Path -Parent $MyInvocation.MyCommand.Path
$HubHome = Join-Path $env:USERPROFILE '.claude-hub'
$Venv = Join-Path $HubHome 'venv'
$Exe = Join-Path $Venv 'Scripts\claude-hub.exe'
$ExeW = Join-Path $Venv 'Scripts\claude-hubw.exe'

function Run([string]$File, [string[]]$Arguments) {
    & $File @Arguments
    if ($LASTEXITCODE -ne 0) { throw "失敗（代碼 $LASTEXITCODE）：$File $Arguments" }
}

# 1. 找 Python 3.10 以上。python.exe 可能是「開啟微軟商店」的空殼，所以要真的跑得起來才算
$Python = $null
foreach ($c in @(@('py', '-3'), @('python'), @('python3'))) {
    if (-not (Get-Command $c[0] -ErrorAction SilentlyContinue)) { continue }
    $extra = @($c | Select-Object -Skip 1)
    try {
        $ErrorActionPreference = 'Continue'
        $found = & $c[0] @extra -X utf8 -c 'import sys; print(sys.executable if sys.version_info >= (3,10) else 0)' 2>$null
    } catch { $found = $null } finally { $ErrorActionPreference = 'Stop' }
    if ($LASTEXITCODE -eq 0 -and $found -and $found -ne '0') { $Python = "$found".Trim(); break }
}
if (-not $Python) {
    Write-Host '找不到 Python 3.10 以上。先安裝再重跑這支：' -ForegroundColor Yellow
    Write-Host '    winget install Python.Python.3.12'
    exit 1
}
Write-Host "Python：$Python"

# 🎯 更新到一半失敗（例如斷網、settings.json 壞掉），不能就這樣不收信了
$Stopped = $false
trap {
    if ($Stopped -and (Test-Path $ExeW)) {
        Start-Process -FilePath $ExeW -WorkingDirectory $HubHome
        Write-Host '更新沒有完成，已重新開始收信。照下面的訊息處理後再跑一次。' -ForegroundColor Yellow
    }
    break
}

# 2. 更新時先停掉正在跑的，否則 .exe 被鎖住裝不進去
New-Item -ItemType Directory -Force -Path $HubHome | Out-Null
if (Test-Path $Exe) {
    & $Exe stop
    if ($LASTEXITCODE -ne 0) { throw '背景程式停不下來。登出 Windows 再登入後重跑' }
    $Stopped = $true
    Start-Sleep -Seconds 2
}

# 3. 裝進獨立環境，不動系統的 Python
if (-not (Test-Path (Join-Path $Venv 'Scripts\python.exe'))) { Run $Python @('-m', 'venv', $Venv) }
Write-Host '安裝套件（slack_sdk、keyring）…'
Run (Join-Path $Venv 'Scripts\python.exe') @('-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', '--upgrade', $Here)
if (-not (Test-Path $Exe)) { throw "裝完找不到 $Exe，可能被防毒軟體隔離" }

# 4. Claude Code 的兩支 hook（會先備份 settings.json）
Run $Exe @('install-hooks')

# 5. 登入 Windows 時自動啟動：放在使用者自己的「啟動」資料夾，不需要系統管理員權限
$Link = Join-Path ([Environment]::GetFolderPath('Startup')) 'claude-hub.lnk'
$Shell = New-Object -ComObject WScript.Shell
$Shortcut = $Shell.CreateShortcut($Link)
$Shortcut.TargetPath = $ExeW
$Shortcut.WorkingDirectory = $HubHome
$Shortcut.Description = 'claude-hub：Slack 與本機 Claude session 的收件轉接'
$Shortcut.Save()
Write-Host "開機啟動：$Link"

# 6. 週用量與自動叫醒外掛（選用；裝過就跟著更新）
$Mod = Join-Path $HubHome 'usage-mod'
if ($UsageMod -or (Test-Path (Join-Path $Mod 'hooks\register.ts'))) {
    # 🔧 路徑會放進 TypeScript 的單引號字串：反斜線改斜線，使用者名稱裡的單引號要跳脫
    $TsExe = $Exe.Replace('\', '/').Replace("'", "\'")
    $TsHome = $HubHome.Replace('\', '/').Replace("'", "\'")
    New-Item -ItemType Directory -Force -Path $Mod | Out-Null
    Copy-Item -Path (Join-Path $Here 'usage-mod\*') -Destination $Mod -Recurse -Force
    $Ts = Join-Path $Mod 'hooks\register.ts'
    $Text = [System.IO.File]::ReadAllText($Ts).Replace('__CLAUDE_HUB_EXE__', $TsExe)
    [System.IO.File]::WriteAllText($Ts, $Text, (New-Object System.Text.UTF8Encoding($false)))
    $Ts = Join-Path $Mod 'hooks\wake.ts'
    $Text = [System.IO.File]::ReadAllText($Ts).Replace('__CLAUDE_HUB_EXE__', $TsExe).Replace('__CLAUDE_HUB_HOME__', $TsHome)
    [System.IO.File]::WriteAllText($Ts, $Text, (New-Object System.Text.UTF8Encoding($false)))
    $Old = [Environment]::GetEnvironmentVariable('CLAUDE_CODE_PLUGIN_DIRS', 'User')
    if (-not $UsageMod) {
        Write-Host '外掛已一起更新；Claude 要完全關掉重開才會用新的'   # 🔧 不動環境變數：可能是使用者自己停用的
    } elseif (-not $Old) {
        [Environment]::SetEnvironmentVariable('CLAUDE_CODE_PLUGIN_DIRS', $Mod, 'User')
        Write-Host '週用量外掛已裝；Claude 要完全關掉重開才會載入'
    } elseif ($Old -ne $Mod) {
        Write-Host "CLAUDE_CODE_PLUGIN_DIRS 已經有別的值，沒有改。請自行把這個路徑加進去：$Mod" -ForegroundColor Yellow
    }
}

# 7. 啟動
Start-Process -FilePath $ExeW -WorkingDirectory $HubHome
Start-Sleep -Seconds 3
& $Exe status
Write-Host ''
Write-Host '安裝完成。接下來照 README.md 的第 2 步。指令的完整路徑：' -ForegroundColor Green
Write-Host "    & `"$Exe`" help"
