param(
    [string]$OutDir = "dist",
    [string]$VenvDir = ".venv-win"
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

$UvCmd = Get-Command uv -ErrorAction SilentlyContinue
$UvPath = if ($UvCmd) { $UvCmd.Source } else { Join-Path $env:USERPROFILE ".local\bin\uv.exe" }
if (-not (Test-Path $UvPath)) {
    throw "未找到 uv.exe，请先安装 uv 或将其加入 PATH。"
}

Write-Host "[1/4] 准备 Windows Python 3.12 打包环境..."
& $UvPath python install 3.12
& $UvPath venv $VenvDir --python 3.12 --clear
$VenvPython = Join-Path $RepoRoot "$VenvDir\Scripts\python.exe"

Write-Host "[2/4] 安装固定版本依赖 (windows-renew/requirements.txt)..."
& $UvPath pip install --python $VenvPython -r "$RepoRoot\windows-renew\requirements.txt"

Write-Host "[3/4] 运行 Windows 续期助手单元测试..."
$env:PYTHONPATH = "$RepoRoot\windows-renew;$RepoRoot\server"
& $VenvPython -B -m unittest discover -s tests -p "test_windows_renew.py" -v
if ($LASTEXITCODE -ne 0) {
    throw "Windows 续期助手单元测试失败。"
}

Write-Host "[4/4] 打包 dist\GDJT-Renew.exe ..."
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$DistAbs = (Resolve-Path $OutDir).Path
$WorkAbs = Join-Path $RepoRoot "build\pyinstaller-work"
New-Item -ItemType Directory -Force -Path $WorkAbs | Out-Null

& $VenvPython -m PyInstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name GDJT-Renew `
    --paths "$RepoRoot\windows-renew" `
    --distpath $DistAbs `
    --workpath $WorkAbs `
    --specpath "$RepoRoot\build" `
    "$RepoRoot\windows-renew\main.py"
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller 打包失败。"
}

$ExePath = Join-Path $DistAbs "GDJT-Renew.exe"
$proc = Start-Process -FilePath $ExePath -ArgumentList "--self-check" -Wait -PassThru
if ($proc.ExitCode -ne 0) {
    throw "GDJT-Renew.exe --self-check 失败 (exit=$($proc.ExitCode))。"
}

Write-Host "打包完成: $ExePath"
