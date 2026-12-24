$ErrorActionPreference = 'SilentlyContinue'
$out = 'C:\Users\Administrator\Desktop\KJJ\tools\update_restart.txt'
"=== $(Get-Date) ===" | Out-File $out -Encoding utf8

$src = 'C:\Users\Administrator\Desktop\KJJ\plugins\fl_control.dll'
"src exists=" + (Test-Path $src) + " size=" + ((Get-Item $src).Length) | Out-File $out -Append -Encoding utf8

# 找到直播助手当前版本目录
$base = Join-Path $env:APPDATA 'Tencent\xwechat\XPlugin\Plugins\FinderLive'
$destDir = $null
$exe = $null
foreach ($v in (Get-ChildItem $base -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending)) {
    $ed = Join-Path $v.FullName 'extracted'
    $od = Join-Path $ed 'obs-plugins'
    if ((Test-Path (Join-Path $ed 'finderlive.exe')) -and (Test-Path $od)) {
        $destDir = $od
        $exe = Join-Path $ed 'finderlive.exe'
        break
    }
}
"destDir=$destDir" | Out-File $out -Append -Encoding utf8
"exe=$exe" | Out-File $out -Append -Encoding utf8
if (-not $destDir -or -not $exe) {
    "未找到直播助手插件目录，已停止。" | Out-File $out -Append -Encoding utf8
    exit 1
}

# 关闭助手与 OBS 内核
Get-Process finderlive, finderliveobs | ForEach-Object {
    "stop $($_.ProcessName) pid=$($_.Id)" | Out-File $out -Append -Encoding utf8
    Stop-Process -Id $_.Id -Force
}
Start-Sleep -Seconds 3

# 复制插件（旧 DLL 已随进程卸载，可覆盖）
Copy-Item -LiteralPath $src -Destination (Join-Path $destDir 'fl_control.dll') -Force
$dst = Join-Path $destDir 'fl_control.dll'
"copied exists=" + (Test-Path $dst) + " size=" + ((Get-Item $dst).Length) | Out-File $out -Append -Encoding utf8

# 清空旧插件日志
$log = Join-Path $env:TEMP 'kjj_fl_plugin.log'
if (Test-Path $log) {
    Move-Item $log ($log + '.old') -Force
}

# 用原参数重新打开（如果失败，请从微信里手动打开直播助手）
$args = '--user-lib-dir="E:\WeChat\Weixin\4.2.1.52" --no-sandbox --is_xwechat=true --mojo-named-platform-channel-pipe=7164.8564.16741570280059102590'
Start-Process -FilePath $exe -ArgumentList $args -WorkingDirectory 'E:\WeChat\Weixin\4.2.1.52'
Start-Sleep -Seconds 8

"finderlive count=" + ((Get-Process finderlive | Measure-Object).Count) | Out-File $out -Append -Encoding utf8
"finderliveobs count=" + ((Get-Process finderliveobs | Measure-Object).Count) | Out-File $out -Append -Encoding utf8
$ports = Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -ge 47821 -and $_.LocalPort -le 47830 }
"listening ports=" + (($ports | ForEach-Object { $_.LocalPort }) -join ',') | Out-File $out -Append -Encoding utf8
"plugin log exists=" + (Test-Path $log) | Out-File $out -Append -Encoding utf8
if (Test-Path $log) {
    "--- plugin log ---" | Out-File $out -Append -Encoding utf8
    Get-Content $log -Tail 60 | Out-File $out -Append -Encoding utf8
}
"=== done ===" | Out-File $out -Append -Encoding utf8
