$ErrorActionPreference = 'SilentlyContinue'
$base = Join-Path $env:APPDATA 'Tencent\xwechat\XPlugin\Plugins\FinderLive'
$global:WatchLog = 'C:\Users\Administrator\Desktop\KJJ\tools\plugin_watch.log'

function Log-Line([string]$text) {
    $line = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') + '] ' + $text
    Add-Content -Path $global:WatchLog -Value $line -Encoding UTF8
}

Log-Line "watcher start: $base"
if (-not (Test-Path $base)) {
    Log-Line "base path missing"
}

$fsw = New-Object System.IO.FileSystemWatcher
$fsw.Path = $base
$fsw.Filter = 'fl_control*'
$fsw.IncludeSubdirectories = $true
$fsw.NotifyFilter = [System.IO.NotifyFilters]::FileName -bor `
                    [System.IO.NotifyFilters]::LastWrite -bor `
                    [System.IO.NotifyFilters]::CreationTime -bor `
                    [System.IO.NotifyFilters]::Size
$fsw.EnableRaisingEvents = $true

Register-ObjectEvent -InputObject $fsw -EventName 'Renamed' -Action {
    $e = $Event.SourceEventArgs
    $ts = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') + '] '
    Add-Content -Path $global:WatchLog -Value ($ts + ("RENAMED  old={0}  new={1}" -f $e.OldFullPath, $e.FullPath)) -Encoding UTF8
} | Out-Null

Register-ObjectEvent -InputObject $fsw -EventName 'Deleted' -Action {
    $e = $Event.SourceEventArgs
    $ts = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') + '] '
    Add-Content -Path $global:WatchLog -Value ($ts + ("DELETED  {0}" -f $e.FullPath)) -Encoding UTF8
} | Out-Null

Register-ObjectEvent -InputObject $fsw -EventName 'Created' -Action {
    $e = $Event.SourceEventArgs
    $ts = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') + '] '
    Add-Content -Path $global:WatchLog -Value ($ts + ("CREATED  {0}" -f $e.FullPath)) -Encoding UTF8
} | Out-Null

Register-ObjectEvent -InputObject $fsw -EventName 'Changed' -Action {
    $e = $Event.SourceEventArgs
    $ts = '[' + (Get-Date -Format 'yyyy-MM-dd HH:mm:ss.fff') + '] '
    Add-Content -Path $global:WatchLog -Value ($ts + ("CHANGED  {0}" -f $e.FullPath)) -Encoding UTF8
} | Out-Null

Write-Host "正在监控: $base"
Write-Host "日志文件: $global:WatchLog"
Write-Host "关闭窗口或按 Ctrl+C 停止。"
while ($true) { Start-Sleep -Seconds 1 }
