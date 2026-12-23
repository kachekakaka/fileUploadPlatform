[CmdletBinding()]
param(
    [Parameter(Mandatory, Position = 0)]
    [ValidateSet('server', 'worker')]
    [string]$Role,

    [Parameter(Position = 1)]
    [string]$DataDirectory,

    [string]$ConfigPath,

    [string]$ApiUrl = 'http://127.0.0.1:8765',

    [string]$BilibiliConfig,

    [string]$BaiduConfig
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot 'runtime/python.exe'

function Test-WindowsDriveAbsolutePath([string]$Value) {
    return [bool]($Value -and ($Value -match '^[A-Za-z]:[\\/]') -and -not ($Value -match '^\\\\'))
}

if ($ConfigPath -and $DataDirectory) {
    throw '-ConfigPath 与 -DataDirectory 不可同时传入，请二选一。'
}

if ($ConfigPath) {
    if (-not (Test-WindowsDriveAbsolutePath $ConfigPath)) {
        throw 'ConfigPath 必须是明确的本机盘符绝对路径。'
    }
    $resolvedConfig = $ConfigPath
} else {
    if (-not (Test-WindowsDriveAbsolutePath $DataDirectory)) {
        throw '请提供明确的本机盘符绝对路径 -ConfigPath 或 -DataDirectory。'
    }
    if (-not (Test-Path -LiteralPath $DataDirectory)) {
        New-Item -ItemType Directory -Path $DataDirectory -Force | Out-Null
    }
    $payload = [ordered]@{
        data_dir      = $DataDirectory
        api_url       = $ApiUrl
        dashboard_dir = (Join-Path $PSScriptRoot 'dashboard')
    }
    if ($BilibiliConfig) { $payload['bilibili_config'] = $BilibiliConfig }
    if ($BaiduConfig) { $payload['baidu_config'] = $BaiduConfig }
    $resolvedConfig = Join-Path $DataDirectory ("start-config-$Role.json")
    $tmpConfig = Join-Path $DataDirectory (".start-config-$Role-" + [guid]::NewGuid().ToString('N') + '.tmp')
    $json = $payload | ConvertTo-Json -Depth 4
    try {
        [System.IO.File]::WriteAllText($tmpConfig, $json, [System.Text.UTF8Encoding]::new($false))
        Move-Item -LiteralPath $tmpConfig -Destination $resolvedConfig -Force
    } finally {
        if (Test-Path -LiteralPath $tmpConfig) {
            Remove-Item -LiteralPath $tmpConfig -Force -ErrorAction SilentlyContinue
        }
    }
}

& $python -m upload_platform $Role --config $resolvedConfig
exit $LASTEXITCODE
