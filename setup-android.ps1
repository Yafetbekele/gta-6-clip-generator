$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
$pythonPath = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Create the project Python environment first.' }
$toolsPath = Join-Path $PSScriptRoot 'tools\android'
$adbPath = Join-Path $toolsPath 'platform-tools\adb.exe'
if (-not (Test-Path -LiteralPath $adbPath)) {
    New-Item -ItemType Directory -Force -Path $toolsPath | Out-Null
    $archivePath = Join-Path $toolsPath 'platform-tools.zip'
    Invoke-WebRequest -Uri 'https://dl.google.com/android/repository/platform-tools-latest-windows.zip' -OutFile $archivePath
    Expand-Archive -LiteralPath $archivePath -DestinationPath $toolsPath -Force
}
& $pythonPath -m pip install -e '.[android]'
if ($LASTEXITCODE -ne 0) { throw 'Android Python dependency installation failed.' }
if (-not (Test-Path -LiteralPath 'android-upload.json')) {
    & $pythonPath -m gta_clips.android_upload init
    if ($LASTEXITCODE -ne 0) { throw 'Could not create Android settings.' }
}
& $adbPath devices -l
Write-Host 'Unlock your phone and approve its USB debugging prompt. Then open Android Uploader.cmd.'
