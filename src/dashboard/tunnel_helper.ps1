param(
    [ValidateSet("start", "stop")]
    [string]$Action = "start",
    [switch]$NoBrowser
)

$ErrorActionPreference = "Continue"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8

$Repo = "D:\master_thesis\scip-water-scarcity-gis-ai-main"
$ComposeArgs = @("--env-file", ".env.recovery", "--env-file", ".env.web", "-f", "compose.web.yaml")

function Invoke-Compose {
    param([string[]]$ExtraArgs)
    Push-Location $Repo
    try {
        & docker compose @ComposeArgs @ExtraArgs
        return $LASTEXITCODE
    } finally {
        Pop-Location
    }
}

if ($Action -eq "stop") {
    Write-Host "==============================================================" -ForegroundColor Cyan
    Write-Host "  正在關閉 Cloudflare Tunnel 公網 HTTPS 通道" -ForegroundColor Cyan
    Write-Host "==============================================================" -ForegroundColor Cyan
    Write-Host ""
    [void](Invoke-Compose @("--profile", "tunnel-quick", "stop", "tunnel-quick"))
    [void](Invoke-Compose @("--profile", "tunnel-quick", "rm", "-f", "tunnel-quick"))
    $env:ALLOW_TRYCLOUDFLARE = "false"
    [void](Invoke-Compose @("up", "-d", "web", "nginx"))
    Write-Host ""
    Write-Host "[OK] 公網 HTTPS 通道已關閉！本機仍可由 http://localhost:8780/ 存取。" -ForegroundColor Green
    exit 0
}

Write-Host "==============================================================" -ForegroundColor Cyan
Write-Host "  啟動 Cloudflare Tunnel 公網 HTTPS（免開防火牆、免費綠鎖頭）" -ForegroundColor Cyan
Write-Host "==============================================================" -ForegroundColor Cyan
Write-Host ""

& docker info 2>$null | Out-Null
if ($LASTEXITCODE -ne 0) {
    Write-Host "[錯誤] Docker Desktop 尚未啟動，請先開啟 Docker Desktop 再重試。" -ForegroundColor Red
    exit 1
}

Write-Host "[1/3] 開啟後端臨時 HTTPS 網域白名單（ALLOW_TRYCLOUDFLARE=true）..."
$env:ALLOW_TRYCLOUDFLARE = "true"
if ((Invoke-Compose @("up", "-d", "web", "nginx")) -ne 0) {
    Write-Host "[錯誤] 啟動 web / nginx 失敗。" -ForegroundColor Red
    exit 1
}

Write-Host "[2/3] 啟動 Cloudflare Quick Tunnel 容器..."
if ((Invoke-Compose @("--profile", "tunnel-quick", "up", "-d", "--force-recreate", "tunnel-quick")) -ne 0) {
    Write-Host "[錯誤] 啟動 Cloudflare Tunnel 失敗，請檢查網路連線。" -ForegroundColor Red
    exit 1
}

Write-Host "[3/3] 正在取得專屬 HTTPS 網址（最多等待 35 秒）..."
$TunnelUrl = $null
for ($i = 1; $i -le 35; $i++) {
    $logs = (& docker logs thesis-water-tunnel-quick 2>&1) -join "`n"
    if ($logs -match 'https://[a-z0-9-]+\.trycloudflare\.com') {
        $TunnelUrl = $Matches[0]
        if ($logs -match 'Registered tunnel connection' -or $i -ge 12) {
            break
        }
    }
    Start-Sleep -Seconds 1
}

if (-not $TunnelUrl) {
    Write-Host "[警告] 等待逾時，尚未擷取到網址。請查看以下容器日誌：" -ForegroundColor Yellow
    & docker logs --tail 25 thesis-water-tunnel-quick
    exit 1
}

try { Set-Clipboard -Value $TunnelUrl } catch { }

Write-Host ""
Write-Host "==============================================================" -ForegroundColor Green
Write-Host "  [OK] 公網 HTTPS 網址已就緒：" -ForegroundColor Green
Write-Host "       $TunnelUrl" -ForegroundColor White
Write-Host "  （已自動複製到剪貼簿，可直接貼給同學或指導教授！）" -ForegroundColor Green
Write-Host "  提醒：展示完畢請雙擊「關閉公網HTTPS連結.bat」立即關閉通道。" -ForegroundColor Yellow
Write-Host "==============================================================" -ForegroundColor Green

if (-not $NoBrowser) {
    Start-Process $TunnelUrl
}
exit 0