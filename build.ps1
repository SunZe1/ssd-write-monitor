param(
    [string]$PythonPath = "$env:USERPROFILE\.conda\envs\query\python.exe",
    [switch]$SkipTests
)
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    if (-not (Test-Path -LiteralPath $PythonPath)) {
        $PythonPath = (Get-Command python -ErrorAction Stop).Source
    }
    $Version = (& $PythonPath -c "from version import __version__; print(__version__)").Trim()
    if (-not $Version) { throw '无法从 version.py 读取版本号。' }
    $VersionInfoText = Get-Content -LiteralPath 'assets/version_info.txt' -Raw -Encoding UTF8
    if ($VersionInfoText -notmatch [regex]::Escape("StringStruct('FileVersion', '$Version')")) {
        throw "assets/version_info.txt 与 version.py 版本 ($Version) 不一致。"
    }
    if (-not $SkipTests) {
        & $PythonPath -m unittest discover -s tests -v
        if ($LASTEXITCODE -ne 0) { throw '测试失败，停止打包。' }
    }
    & $PythonPath -m PyInstaller --noconfirm ssd_monitor.spec
    if ($LASTEXITCODE -ne 0) { throw 'PyInstaller 打包失败。' }
    Copy-Item -LiteralPath 'dist/SSDMonitor.exe' -Destination 'SSDMonitor.exe' -Force
    $ZipPath = "dist/SSDMonitor-$Version-portable.zip"
    Compress-Archive -Path 'dist/SSDMonitor.exe','使用说明.txt','third_party' -DestinationPath $ZipPath -Force
    Write-Host "已生成 SSDMonitor.exe 和 $ZipPath"
} finally {
    Pop-Location
}
