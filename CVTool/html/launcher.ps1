# 多媒体工具箱启动器
# 由 启动CVTool.bat 调用。请在 PowerShell 中运行，不要直接双击本文件。

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$pyDir = Join-Path $root 'python'
$port = 47866
$base = "http://127.0.0.1:$port"

function Test-Backend {
    try {
        $r = Invoke-WebRequest -Uri "$base/api/ping" -TimeoutSec 2 -UseBasicParsing
        return ($r.StatusCode -eq 200)
    } catch {
        return $false
    }
}

Write-Host ""
Write-Host "============================================" -ForegroundColor Cyan
Write-Host "   多媒体工具箱" -ForegroundColor Cyan
Write-Host "============================================" -ForegroundColor Cyan
Write-Host ""

# 服务已在运行则直接开页面
if (Test-Backend) {
    Write-Host "服务已在运行，正在打开页面..." -ForegroundColor Green
    Start-Process $base
    Start-Sleep -Seconds 1
    exit 0
}

# 查找 Python 解释器
$py = $null
foreach ($name in @('python', 'py')) {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) { $py = $cmd.Source; break }
}

if (-not $py) {
    Write-Host "[错误] 没有找到 Python。" -ForegroundColor Red
    Write-Host "请先安装 Python 3.10 或以上版本，安装时勾选 Add to PATH。"
    Write-Host ""
    Read-Host "按回车键退出"
    exit 1
}

if (-not (Test-Path (Join-Path $pyDir 'app.py'))) {
    Write-Host "[错误] 找不到 app.py，目录结构可能不完整：" -ForegroundColor Red
    Write-Host "  $pyDir"
    Write-Host ""
    Read-Host "按回车键退出"
    exit 1
}

Write-Host "正在启动服务，首次启动需要加载模型，请稍候..."
Write-Host ""

$proc = Start-Process -FilePath $py `
    -ArgumentList 'app.py' `
    -WorkingDirectory $pyDir `
    -WindowStyle Minimized `
    -PassThru

Write-Host "等待服务就绪 " -NoNewline
$ready = $false
for ($i = 1; $i -le 120; $i++) {
    Start-Sleep -Seconds 1
    if ($i % 2 -eq 0) { Write-Host "." -NoNewline }
    if (Test-Backend) { $ready = $true; break }
}
Write-Host ""
Write-Host ""

if ($ready) {
    Write-Host "服务已就绪，正在打开页面..." -ForegroundColor Green
    Write-Host "如果浏览器没有自动弹出，请手动访问： $base"
    Start-Process $base
    Start-Sleep -Seconds 2
    exit 0
}

Write-Host "[超时] 服务启动失败，超过 120 秒仍未就绪。" -ForegroundColor Red
Write-Host ""
Write-Host "排查建议："
Write-Host "  1. 查看任务栏中最小化的窗口，里面有具体报错信息"
Write-Host "  2. 确认已安装依赖：cd python; pip install -r requirements.txt"
Write-Host "  3. 确认端口 $port 没有被其他程序占用"
Write-Host ""
Read-Host "按回车键退出"
exit 1
