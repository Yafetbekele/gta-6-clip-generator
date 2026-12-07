param([switch]$Remove)
$ErrorActionPreference = 'Stop'
$taskName = 'Twitch Clips Android Posting'
if ($Remove) { Unregister-ScheduledTask -TaskName $taskName -Confirm:$false -ErrorAction SilentlyContinue; return }
$pythonPath = Join-Path $PSScriptRoot '.venv\Scripts\pythonw.exe'
$settingsPath = Join-Path $PSScriptRoot 'android-upload.json'
if (-not (Test-Path -LiteralPath $pythonPath)) { throw 'Run setup-android.ps1 first.' }
$arguments = '-m gta_clips.android_upload --settings "' + $settingsPath + '" tick'
$action = New-ScheduledTaskAction -Execute $pythonPath -Argument $arguments -WorkingDirectory $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 5)
$principal = New-ScheduledTaskPrincipal -UserId ([System.Security.Principal.WindowsIdentity]::GetCurrent().Name) -LogonType Interactive -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Minutes 45)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Description 'Check native Android posting every five minutes, without a console. Per-account 3/day limit and randomized spacing still apply.' -Force | Out-Null
Write-Host 'Installed silent Android schedule. Posting stays OFF until tested accounts are enabled and Start is selected.'
