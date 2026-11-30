# 管理者のPowerShellで1回実行します。専用Python以外を指定しないでください。
# 例: .\setup_windows_firewall.ps1 -PythonPath 'C:\ai-gate-python\python.exe'
#Requires -RunAsAdministrator
param(
    [Parameter(Mandatory = $true)]
    [string]$PythonPath
)
$ErrorActionPreference = 'Stop'
$exe = (Resolve-Path -LiteralPath $PythonPath).Path
if (-not (Test-Path -LiteralPath $exe -PathType Leaf) -or
    [IO.Path]::GetFileName($exe) -ine 'python.exe') {
    throw '専用に配置した python.exe の絶対パスを指定してください。'
}
Set-NetFirewallProfile -Profile Domain,Private,Public -Enabled True
$name = 'AI検問所 専用Python 外向き通信の遮断'
$existing = @(Get-NetFirewallRule -DisplayName $name -ErrorAction SilentlyContinue)
if ($existing.Count -gt 0) {
    $existing | Remove-NetFirewallRule
}
New-NetFirewallRule -DisplayName $name -Direction Outbound -Action Block `
    -Enabled True -Profile Any -Program $exe -Protocol Any `
    -LocalAddress Any -RemoteAddress Any | Out-Null
Write-Host '専用Pythonの外向き通信を遮断しました。AI検問所は実行ごとに規則と通信の遮断を確認します。'
