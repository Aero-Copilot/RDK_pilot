# ============================================================
# 语音识别后端 一键打包脚本
# ------------------------------------------------------------
# 用法:
#   1) 双击运行, 或 在 PowerShell 里执行:  .\build.ps1
#   2) 完成后产物在:  dist\ASRBackend\
#      (命令行版: ASRBackend.exe  +  依赖文件夹)
#   3) 模型不会打包进 exe (体积太大), 首次运行会从魔搭下载到本地缓存:
#         %USERPROFILE%\.cache\modelscope\
#      在联网机上先跑一次就会缓存好, 之后可离线使用.
# ============================================================

$ErrorActionPreference = "Stop"

# ---- 1. 定位虚拟环境 ----
$Root       = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot   = Split-Path -Parent $Root
$VenvPython = Join-Path $RepoRoot "asr-venv\Scripts\python.exe"
$VenvPyInst = Join-Path $RepoRoot "asr-venv\Scripts\pyinstaller.exe"

if (-not (Test-Path $VenvPython)) {
    Write-Host "[ERROR] 找不到虚拟环境: $VenvPython" -ForegroundColor Red
    Write-Host "请先创建: python -m venv $RepoRoot\asr-venv"
    exit 1
}

# ---- 2. 确保 PyInstaller 已安装 ----
if (-not (Test-Path $VenvPyInst)) {
    Write-Host "[INFO] 安装 PyInstaller..." -ForegroundColor Cyan
    & (Join-Path $RepoRoot "asr-venv\Scripts\pip.exe") install pyinstaller | Out-Null
}

# ---- 3. 清理旧产物 ----
Write-Host "[INFO] 清理旧的 build / dist ..." -ForegroundColor Cyan
Remove-Item -Recurse -Force "$Root\build" -ErrorAction SilentlyContinue
Remove-Item -Recurse -Force "$Root\dist"  -ErrorAction SilentlyContinue

# ---- 4. 打包 ----
Write-Host "[INFO] 开始 PyInstaller 打包 (这个过程约 3~10 分钟) ..." -ForegroundColor Cyan
Push-Location $Root
try {
    & $VenvPyInst asr.spec --noconfirm --clean
    if ($LASTEXITCODE -ne 0) {
        Write-Host "[ERROR] PyInstaller 退出码 $LASTEXITCODE" -ForegroundColor Red
        exit $LASTEXITCODE
    }
}
finally {
    Pop-Location
}

# ---- 5. 汇总 ----
$exePath = "$Root\dist\ASRBackend\ASRBackend.exe"
if (-not (Test-Path $exePath)) {
    Write-Host "[ERROR] 产物未生成, 请向上翻日志看报错." -ForegroundColor Red
    exit 1
}

$totalMB = [math]::Round(
    (Get-ChildItem "$Root\dist\ASRBackend" -Recurse |
     Measure-Object Length -Sum).Sum / 1MB, 1)

Write-Host ""
Write-Host "============================================================"
Write-Host "  打包完成 ✓" -ForegroundColor Green
Write-Host "  产物目录: $Root\dist\ASRBackend"
Write-Host "  总  体积: $totalMB MB"
Write-Host "  启动方式: cd dist\ASRBackend && .\ASRBackend.exe"
Write-Host "  默认端口: 8899"
Write-Host "  健康检查: http://localhost:8899/health"
Write-Host "============================================================"
Write-Host ""
Write-Host "注: 模型不会嵌入 exe. 首次运行会联网从 ModelScope 下载"
Write-Host "    SenseVoiceSmall (~150MB) + fsmn-vad (~100MB) 到本地缓存."
Write-Host "    之后完全离线可用."
