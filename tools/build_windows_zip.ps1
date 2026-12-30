[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$OutputDirectory,

    [string]$BuildPython = 'python',

    [string]$EngineDirectory,
    [string]$EngineNoticesDirectory,
    [string]$EngineBuildId,
    [string]$EngineSourceRevision,
    [string[]]$EngineDependencies = @(),
    [string]$BaiduEngineDirectory,
    [string]$BaiduEngineNoticesDirectory,
    [string]$BaiduEngineBuildId,
    [string]$BaiduEngineSourceRevision,
    [string[]]$BaiduEngineDependencies = @(),
    [string]$GdriveEngineDirectory,
    [string]$GdriveEngineNoticesDirectory,
    [string]$GdriveEngineBuildId,
    [string]$GdriveEngineSourceRevision,
    [string[]]$GdriveEngineDependencies = @(),
    [string]$MuMuSourceRevision,
    [ValidatePattern('^[a-z0-9][a-z0-9.-]*$')]
    [string]$PortableRevision = 'mumu-portable.1'
)

$ErrorActionPreference = 'Stop'
$PSNativeCommandUseErrorActionPreference = $true
$repository = Split-Path $PSScriptRoot -Parent
$pythonRelease = '3.13.17'
$pythonAbi = '313'
$output = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($OutputDirectory)
$hasBilibili = [bool]($EngineDirectory -or $EngineNoticesDirectory -or $EngineBuildId -or
    $EngineSourceRevision -or $EngineDependencies.Count)
$hasBaidu = [bool]($BaiduEngineDirectory -or $BaiduEngineNoticesDirectory -or $BaiduEngineBuildId -or
    $BaiduEngineSourceRevision -or $BaiduEngineDependencies.Count)
$hasGdrive = [bool]($GdriveEngineDirectory -or $GdriveEngineNoticesDirectory -or $GdriveEngineBuildId -or
    $GdriveEngineSourceRevision -or $GdriveEngineDependencies.Count)
$portable = [bool]($hasBilibili -or $hasBaidu -or $hasGdrive -or $MuMuSourceRevision)
if ($portable -and !$hasBilibili -and !$hasBaidu -and !$hasGdrive) {
    throw 'Portable packaging needs at least one production engine (Bilibili, Baidu, or Google Drive).'
}
function Assert-NoReparsePoint([string]$Path, [string]$Label) {
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "$Label cannot be a reparse point: $Path"
    }
}

function Assert-NoReparseSubdirs([string]$Root, [string]$Label) {
    Assert-NoReparsePoint -Path $Root -Label $Label
    foreach ($dir in (Get-ChildItem -LiteralPath $Root -Recurse -Directory -Force)) {
        if ($dir.Attributes -band [IO.FileAttributes]::ReparsePoint) {
            throw "$Label contains a reparse point directory: $($dir.FullName)"
        }
    }
}

if ($hasBilibili) {
    if (!$EngineDirectory -or !$EngineNoticesDirectory -or
        $EngineBuildId -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$' -or
        $EngineBuildId -like '*-fixture' -or $EngineBuildId.EndsWith('.') -or
        $EngineSourceRevision -cnotmatch '^[0-9a-f]{40}$' -or $MuMuSourceRevision -cnotmatch '^[0-9a-f]{40}$') {
        throw 'Portable Bilibili packaging needs a production engine directory, license directory, build ID, and full engine and MuMu Git revisions.'
    }
    $engineSource = (Resolve-Path -LiteralPath $EngineDirectory).Path
    $noticesSource = (Resolve-Path -LiteralPath $EngineNoticesDirectory).Path
    Assert-NoReparsePoint -Path $engineSource -Label 'EngineDirectory'
    Assert-NoReparseSubdirs -Root $noticesSource -Label 'EngineNoticesDirectory'
    $engineNames = @('bilibili-upload-engine.exe', 'capabilities.json') + $EngineDependencies
    foreach ($dependency in $EngineDependencies) {
        if ($dependency -notmatch '^[A-Za-z0-9_.-]+\.dll$') { throw "Invalid engine dependency: $dependency" }
    }
    foreach ($name in $engineNames) {
        $item = Get-Item -LiteralPath (Join-Path $engineSource $name)
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Engine input is not a regular file: $name"
        }
    }
    foreach ($name in @('ENGINE.md', 'LICENSE.engine', 'LICENSE.biliup', 'rust-dependencies.json')) {
        $leaf = Join-Path $noticesSource $name
        if (!(Test-Path -LiteralPath $leaf -PathType Leaf)) { throw "Missing engine notice: $name" }
        Assert-NoReparsePoint -Path $leaf -Label "Engine notice $name"
    }
    $rustNoticeDir = Join-Path $noticesSource 'rust'
    if (!(Test-Path -LiteralPath $rustNoticeDir -PathType Container)) { throw 'Missing engine notice: rust' }
    Assert-NoReparsePoint -Path $rustNoticeDir -Label 'Engine notice rust'
}
if ($hasBaidu) {
    if (!$BaiduEngineDirectory -or !$BaiduEngineNoticesDirectory -or
        $BaiduEngineBuildId -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$' -or
        $BaiduEngineBuildId -like '*-fixture' -or $BaiduEngineBuildId.EndsWith('.') -or
        $BaiduEngineSourceRevision -cnotmatch '^[0-9a-f]{40}$') {
        throw 'Portable Baidu packaging needs a production engine directory, notice directory, build ID, and full 40-char engine Git revision.'
    }
    if ($MuMuSourceRevision -and $MuMuSourceRevision -cnotmatch '^[0-9a-f]{40}$') {
        throw 'MuMuSourceRevision must be a full 40-char Git revision.'
    }
    if ($hasBilibili -and $BaiduEngineBuildId.ToLowerInvariant() -eq $EngineBuildId.ToLowerInvariant()) {
        throw "Bilibili and Baidu engine build IDs must be distinct: $BaiduEngineBuildId"
    }
    $baiduEngineSource = (Resolve-Path -LiteralPath $BaiduEngineDirectory).Path
    $baiduNoticesSource = (Resolve-Path -LiteralPath $BaiduEngineNoticesDirectory).Path
    Assert-NoReparsePoint -Path $baiduEngineSource -Label 'BaiduEngineDirectory'
    Assert-NoReparseSubdirs -Root $baiduNoticesSource -Label 'BaiduEngineNoticesDirectory'
    $baiduEngineNames = @('baidu-upload-engine.exe', 'capabilities.json') + $BaiduEngineDependencies
    foreach ($dependency in $BaiduEngineDependencies) {
        if ($dependency -notmatch '^[A-Za-z0-9_.-]+\.dll$') { throw "Invalid Baidu engine dependency: $dependency" }
    }
    foreach ($name in $baiduEngineNames) {
        $item = Get-Item -LiteralPath (Join-Path $baiduEngineSource $name)
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Baidu engine input is not a regular file: $name"
        }
    }
    foreach ($name in @('ENGINE.md', 'LICENSE', 'NOTICE', 'Cargo.lock')) {
        $leaf = Join-Path $baiduNoticesSource $name
        if (!(Test-Path -LiteralPath $leaf -PathType Leaf)) { throw "Missing Baidu engine notice: $name" }
        Assert-NoReparsePoint -Path $leaf -Label "Baidu engine notice $name"
    }
    $depLicDirect = Join-Path $baiduNoticesSource 'dependency-licenses.json'
    $depLicNested = Join-Path $baiduNoticesSource 'docs/import/dependency-licenses.json'
    if (Test-Path -LiteralPath $depLicDirect -PathType Leaf) {
        Assert-NoReparsePoint -Path $depLicDirect -Label 'Baidu engine notice dependency-licenses.json'
    } elseif (Test-Path -LiteralPath $depLicNested -PathType Leaf) {
        Assert-NoReparsePoint -Path $depLicNested -Label 'Baidu engine notice docs/import/dependency-licenses.json'
    } else {
        throw 'Missing Baidu engine notice: dependency-licenses.json'
    }
}
if ($hasGdrive) {
    if (!$GdriveEngineDirectory -or !$GdriveEngineNoticesDirectory -or
        $GdriveEngineBuildId -cnotmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$' -or
        $GdriveEngineBuildId -like '*-fixture' -or $GdriveEngineBuildId.EndsWith('.') -or
        $GdriveEngineSourceRevision -cnotmatch '^[0-9a-f]{40}$') {
        throw 'Portable Google Drive packaging needs a production engine directory, notice directory, build ID, and full 40-char engine Git revision.'
    }
    if ($MuMuSourceRevision -and $MuMuSourceRevision -cnotmatch '^[0-9a-f]{40}$') {
        throw 'MuMuSourceRevision must be a full 40-char Git revision.'
    }
    if ($hasBilibili -and $GdriveEngineBuildId.ToLowerInvariant() -eq $EngineBuildId.ToLowerInvariant()) {
        throw "Bilibili and Google Drive engine build IDs must be distinct: $GdriveEngineBuildId"
    }
    if ($hasBaidu -and $GdriveEngineBuildId.ToLowerInvariant() -eq $BaiduEngineBuildId.ToLowerInvariant()) {
        throw "Baidu and Google Drive engine build IDs must be distinct: $GdriveEngineBuildId"
    }
    $gdriveEngineSource = (Resolve-Path -LiteralPath $GdriveEngineDirectory).Path
    $gdriveNoticesSource = (Resolve-Path -LiteralPath $GdriveEngineNoticesDirectory).Path
    Assert-NoReparsePoint -Path $gdriveEngineSource -Label 'GdriveEngineDirectory'
    Assert-NoReparseSubdirs -Root $gdriveNoticesSource -Label 'GdriveEngineNoticesDirectory'
    $gdriveEngineNames = @('gdrive-upload-engine.exe', 'capabilities.json') + $GdriveEngineDependencies
    foreach ($dependency in $GdriveEngineDependencies) {
        if ($dependency -notmatch '^[A-Za-z0-9_.-]+\.dll$') { throw "Invalid Google Drive engine dependency: $dependency" }
    }
    foreach ($name in $gdriveEngineNames) {
        $item = Get-Item -LiteralPath (Join-Path $gdriveEngineSource $name)
        if ($item.PSIsContainer -or ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
            throw "Google Drive engine input is not a regular file: $name"
        }
    }
    foreach ($name in @('ENGINE.md', 'LICENSE', 'NOTICE', 'Cargo.lock')) {
        $leaf = Join-Path $gdriveNoticesSource $name
        if (!(Test-Path -LiteralPath $leaf -PathType Leaf)) { throw "Missing Google Drive engine notice: $name" }
        Assert-NoReparsePoint -Path $leaf -Label "Google Drive engine notice $name"
    }
    $gdDepLicDirect = Join-Path $gdriveNoticesSource 'dependency-licenses.json'
    $gdDepLicNested = Join-Path $gdriveNoticesSource 'docs/import/dependency-licenses.json'
    if (Test-Path -LiteralPath $gdDepLicDirect -PathType Leaf) {
        Assert-NoReparsePoint -Path $gdDepLicDirect -Label 'Google Drive engine notice dependency-licenses.json'
    } elseif (Test-Path -LiteralPath $gdDepLicNested -PathType Leaf) {
        Assert-NoReparsePoint -Path $gdDepLicNested -Label 'Google Drive engine notice docs/import/dependency-licenses.json'
    } else {
        throw 'Missing Google Drive engine notice: dependency-licenses.json'
    }
}

Push-Location $repository
try {
    $version = & $BuildPython -c "import pathlib,tomllib; print(tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['version'])"
    $name = "fileUploadPlatform-$version-windows-x64"
    if ($portable) { $name += "-$PortableRevision" }
    [void](New-Item -ItemType Directory -Path $output -Force)
    $zip = Join-Path $output "$name.zip"
    if (Test-Path -LiteralPath $zip) { throw "ZIP already exists: $zip" }
    $build = Join-Path $output ("build-" + [guid]::NewGuid().ToString('N'))
    $stage = Join-Path $build $name
    $runtime = Join-Path $stage 'runtime'
    $packages = Join-Path $runtime 'Lib/site-packages'
    [void](New-Item -ItemType Directory -Path $packages)

    $embed = Join-Path $build 'python-embed.zip'
    Invoke-WebRequest "https://www.python.org/ftp/python/$pythonRelease/python-$pythonRelease-embed-amd64.zip" -OutFile $embed
    Expand-Archive -LiteralPath $embed -DestinationPath $runtime
    Set-Content -LiteralPath (Join-Path $runtime "python$pythonAbi._pth") -Encoding ascii -Value @(
        "python$pythonAbi.zip"
        '.'
        'Lib/site-packages'
        'import site'
    )

    $wheels = Join-Path $build 'wheels'
    # Build from current package sources; an older local build/lib can contain removed modules.
    $source = Join-Path $build 'source'
    [void](New-Item -ItemType Directory -Path (Join-Path $source 'src'))
    Copy-Item -LiteralPath (Join-Path $repository 'pyproject.toml') -Destination $source
    Copy-Item -LiteralPath (Join-Path $repository 'src/upload_platform') -Destination (Join-Path $source 'src') -Recurse
    & $BuildPython -m pip wheel --no-deps --wheel-dir $wheels $source
    $projectWheel = Get-ChildItem -LiteralPath $wheels -Filter 'upload_platform-*.whl'
    if (@($projectWheel).Count -ne 1) { throw 'Expected one upload-platform wheel.' }
    $install = @(
        '-m', 'pip', 'install', '--disable-pip-version-check', '--no-compile',
        '--constraint', 'requirements-dev.lock', '--target', $packages, '--only-binary=:all:',
        '--platform', 'win_amd64', '--implementation', 'cp', '--python-version', $pythonAbi,
        $projectWheel.FullName
    )
    & $BuildPython @install
    # Load the DLL by its full path before another Win32 extension imports it.
    # pywin32's already-loaded DLL lookup truncates deep installation paths.
    Set-Content -LiteralPath (Join-Path $packages 'zz_upload_platform.pth') -Encoding ascii -Value 'import pywintypes'

    npm --prefix web ci --no-audit --no-fund
    npm --prefix web run build
    Copy-Item -LiteralPath (Join-Path $repository 'web/dist') -Destination (Join-Path $stage 'dashboard') -Recurse
    $schemas = Join-Path $stage 'schemas'
    [void](New-Item -ItemType Directory -Path $schemas)
    Get-ChildItem -LiteralPath (Join-Path $repository 'schemas') -Filter '*.json' -File |
        Copy-Item -Destination $schemas
    $nodeModules = Join-Path $repository 'web/node_modules'
    $licenses = Join-Path $stage 'licenses/frontend'
    foreach ($file in (Get-ChildItem -LiteralPath $nodeModules -Recurse -File -Filter 'LICENSE*')) {
        $target = Join-Path $licenses ([IO.Path]::GetRelativePath($nodeModules, $file.FullName))
        [void](New-Item -ItemType Directory -Path (Split-Path $target -Parent) -Force)
        Copy-Item -LiteralPath $file.FullName -Destination $target
    }
    if ($portable) {
        Copy-Item -LiteralPath (Join-Path $repository 'docs/operations/mumu-control.md') -Destination (Join-Path $stage 'README.md')
    } else {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'windows_start.ps1') -Destination (Join-Path $stage 'Start.ps1')
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'windows_package_readme.md') -Destination (Join-Path $stage 'README.md')
    }
    & (Join-Path $runtime 'python.exe') -B -c "import sqlite3, win32file; from upload_platform import __version__; assert __version__ == '$version'; print(__version__)"
    if ($portable) {
        $manifest = [ordered]@{
            release = $name
            platform_version = $version
            platform_revision = (git rev-parse HEAD)
            platform_working_tree = [bool](git status --porcelain)
            python_version = $pythonRelease
            architecture = 'windows-x64'
        }
        if ($hasBilibili) {
            $engine = Join-Path $stage "engines/$EngineBuildId"
            [void](New-Item -ItemType Directory -Path $engine -Force)
            foreach ($entry in $engineNames) {
                Copy-Item -LiteralPath (Join-Path $engineSource $entry) -Destination $engine
            }
            & (Join-Path $runtime 'python.exe') -B -m upload_platform.portable --inspect-engine $engine --build-id $EngineBuildId
            $engineNotices = Join-Path $stage 'licenses/engine'
            [void](New-Item -ItemType Directory -Path $engineNotices -Force)
            foreach ($entry in (Get-ChildItem -LiteralPath $noticesSource -Recurse -File)) {
                $relative = [IO.Path]::GetRelativePath($noticesSource, $entry.FullName)
                if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                    $entry.Name -notmatch '^(ENGINE\.md|LICENSE[.\w-]*|LICENCE[.\w-]*|COPYING[.\w-]*|COPYRIGHT[.\w-]*|NOTICE[.\w-]*|rust-dependencies\.json|Cargo\.lock)$') {
                    throw "Unexpected engine notice input: $relative"
                }
                $destination = Join-Path $engineNotices $relative
                [void](New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force)
                Copy-Item -LiteralPath $entry.FullName -Destination $destination
            }
            if (!(Get-ChildItem -LiteralPath (Join-Path $engineNotices 'rust') -Recurse -File)) {
                throw 'Rust dependency notices are required.'
            }
            $manifest['engine_build_id'] = $EngineBuildId
            $manifest['engine_revision'] = $EngineSourceRevision
            $manifest['engine_dependencies'] = $EngineDependencies
            $manifest['mumu_revision'] = $MuMuSourceRevision
        }
        if ($hasBaidu) {
            $baiduEngine = Join-Path $stage "engines/$BaiduEngineBuildId"
            [void](New-Item -ItemType Directory -Path $baiduEngine -Force)
            foreach ($entry in $baiduEngineNames) {
                Copy-Item -LiteralPath (Join-Path $baiduEngineSource $entry) -Destination $baiduEngine
            }
            & (Join-Path $runtime 'python.exe') -B -m upload_platform.portable --inspect-baidu-engine $baiduEngine --baidu-build-id $BaiduEngineBuildId
            $baiduNotices = Join-Path $stage 'licenses/baidu-engine'
            [void](New-Item -ItemType Directory -Path $baiduNotices -Force)
            foreach ($entry in (Get-ChildItem -LiteralPath $baiduNoticesSource -Recurse -File)) {
                $relative = [IO.Path]::GetRelativePath($baiduNoticesSource, $entry.FullName)
                if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                    $entry.Name -notmatch '^(ENGINE\.md|README\.md|LICENSE[.\w-]*|LICENCE[.\w-]*|COPYING[.\w-]*|COPYRIGHT[.\w-]*|NOTICE[.\w-]*|dependency-licenses\.json|rust-dependencies\.json|Cargo\.lock)$') {
                    throw "Unexpected Baidu engine notice input: $relative"
                }
                $destination = Join-Path $baiduNotices $relative
                [void](New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force)
                Copy-Item -LiteralPath $entry.FullName -Destination $destination
            }
            $manifest['baidu_engine_build_id'] = $BaiduEngineBuildId
            $manifest['baidu_engine_revision'] = $BaiduEngineSourceRevision
            $manifest['baidu_engine_dependencies'] = $BaiduEngineDependencies
            if (!$hasBilibili -and $MuMuSourceRevision) {
                $manifest['mumu_revision'] = $MuMuSourceRevision
            }
        }
        if ($hasGdrive) {
            $gdriveEngine = Join-Path $stage "engines/$GdriveEngineBuildId"
            [void](New-Item -ItemType Directory -Path $gdriveEngine -Force)
            foreach ($entry in $gdriveEngineNames) {
                Copy-Item -LiteralPath (Join-Path $gdriveEngineSource $entry) -Destination $gdriveEngine
            }
            & (Join-Path $runtime 'python.exe') -B -m upload_platform.portable --inspect-gdrive-engine $gdriveEngine --gdrive-build-id $GdriveEngineBuildId
            $gdriveNotices = Join-Path $stage 'licenses/gdrive-engine'
            [void](New-Item -ItemType Directory -Path $gdriveNotices -Force)
            foreach ($entry in (Get-ChildItem -LiteralPath $gdriveNoticesSource -Recurse -File)) {
                $relative = [IO.Path]::GetRelativePath($gdriveNoticesSource, $entry.FullName)
                if (($entry.Attributes -band [IO.FileAttributes]::ReparsePoint) -or
                    $entry.Name -notmatch '^(ENGINE\.md|README\.md|LICENSE[.\w-]*|LICENCE[.\w-]*|COPYING[.\w-]*|COPYRIGHT[.\w-]*|NOTICE[.\w-]*|dependency-licenses\.json|rust-dependencies\.json|Cargo\.lock)$') {
                    throw "Unexpected Google Drive engine notice input: $relative"
                }
                $destination = Join-Path $gdriveNotices $relative
                [void](New-Item -ItemType Directory -Path (Split-Path $destination -Parent) -Force)
                Copy-Item -LiteralPath $entry.FullName -Destination $destination
            }
            $manifest['gdrive_engine_build_id'] = $GdriveEngineBuildId
            $manifest['gdrive_engine_revision'] = $GdriveEngineSourceRevision
            $manifest['gdrive_engine_dependencies'] = $GdriveEngineDependencies
            if (!$hasBilibili -and !$hasBaidu -and $MuMuSourceRevision) {
                $manifest['mumu_revision'] = $MuMuSourceRevision
            }
        }
        $engineCount = ([int]$hasBilibili) + ([int]$hasBaidu) + ([int]$hasGdrive)
        $controlStartTimeout = [int](& (Join-Path $runtime 'python.exe') -B -c "from upload_platform.portable import control_start_timeout_sec; print(control_start_timeout_sec($engineCount))")
        if ($controlStartTimeout -le 0) {
            throw "Invalid control_start_timeout_sec: $controlStartTimeout"
        }
        $manifest['control_start_timeout_sec'] = $controlStartTimeout
        $manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath (Join-Path $stage 'release.json') -Encoding utf8NoBOM
    }
    Compress-Archive -Path $stage -DestinationPath $zip -CompressionLevel Optimal
    Write-Output $zip
}
finally {
    Pop-Location
}
