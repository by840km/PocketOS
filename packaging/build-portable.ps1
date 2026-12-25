param([string]$Destination = '')
$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
if (-not $Destination) { $Destination = Join-Path $repoRoot 'dist\PocketOS' }
Push-Location $repoRoot
try {
    cargo build --release -p pocketos-launcher --offline
    if ($LASTEXITCODE -ne 0) { throw 'Rust build failed' }
    New-Item -ItemType Directory -Force -Path $Destination | Out-Null
    Copy-Item -LiteralPath (Join-Path $repoRoot 'target\release\PocketOS.exe') -Destination (Join-Path $Destination 'pocketos-core.exe') -Force
    $framework = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
    # CryptSharp provides the SHA-512-crypt format consumed by Debian chpasswd -e.
    $crypt = Join-Path $Destination 'CryptSharp.dll'
    $pkg = Join-Path $env:TEMP ("PocketOS-" + [Guid]::NewGuid().ToString("N") + ".nupkg")
    try {
        Invoke-WebRequest -UseBasicParsing -Uri 'https://api.nuget.org/v3-flatcontainer/cryptsharpofficial/2.1.0/cryptsharpofficial.2.1.0.nupkg' -OutFile $pkg
        if ((Get-FileHash $pkg -Algorithm SHA256).Hash -ne 'bbc45ad062f1cfad29a841642951a7077474e39dc876c0228ef875c40c59c68d') { throw 'CryptSharp package hash mismatch' }
        Add-Type -AssemblyName System.IO.Compression.FileSystem
        $bundle = [IO.Compression.ZipFile]::OpenRead($pkg)
        try {
            [IO.Compression.ZipFileExtensions]::ExtractToFile($bundle.GetEntry('lib/CryptSharp.dll'),$crypt,$true)
        } finally { $bundle.Dispose() }
    } finally { Remove-Item -LiteralPath $pkg -Force -ErrorAction SilentlyContinue }
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'CryptSharp-LICENSE.txt') -Destination $Destination -Force
    $icons = Get-ChildItem (Join-Path $repoRoot 'launcher-ui\icons\browser-*.png') | ForEach-Object { "/resource:$($_.FullName),$($_.Name)" }
    & (Join-Path $framework 'csc.exe') @icons ("/reference:" + $crypt) /nologo /codepage:65001 /target:winexe /optimize+ /platform:x64 ("/out:" + (Join-Path $Destination 'PocketOS.exe')) ("/r:" + (Join-Path $framework 'WPF\PresentationFramework.dll')) ("/r:" + (Join-Path $framework 'WPF\PresentationCore.dll')) ("/r:" + (Join-Path $framework 'WPF\WindowsBase.dll')) /r:System.Xaml.dll (Join-Path $repoRoot 'launcher-ui\PocketLoader.cs') (Join-Path $repoRoot 'launcher-ui\Profile.cs') (Join-Path $repoRoot 'launcher-ui\SessionSetup.cs')
    if ($LASTEXITCODE -ne 0) { throw 'Loader UI build failed' }
    foreach ($binary in @('PocketOS.exe','pocketos-core.exe')) {
        $file = Join-Path (Resolve-Path $Destination).Path $binary
        $bytes = [IO.File]::ReadAllBytes($file)
        $offset = [BitConverter]::ToInt32($bytes,0x3c)
        if ($offset -lt 0 -or $offset+24 -gt $bytes.Length -or [BitConverter]::ToUInt32($bytes,$offset) -ne 0x4550) { throw 'Invalid PE executable' }
        [BitConverter]::GetBytes([uint16]([BitConverter]::ToUInt16($bytes,$offset+22) -bor 0x0400)).CopyTo($bytes,$offset+22)
        [IO.File]::WriteAllBytes($file,$bytes)
    }
    Copy-Item -LiteralPath (Join-Path $repoRoot 'README.md') -Destination $Destination -Force
    Copy-Item -LiteralPath (Join-Path $repoRoot 'docs') -Destination $Destination -Recurse -Force
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Diagnose.cmd') -Destination $Destination -Force
    foreach ($folder in @('qemu','system')) { New-Item -ItemType Directory -Force -Path (Join-Path $Destination $folder) | Out-Null }
    Write-Host "Launcher UI + Rust core packaged at $Destination. Runtime/base image are separate."
} finally { Pop-Location }
