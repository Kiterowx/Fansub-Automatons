param([string]$ResultFile)
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

function Get-ArchiveHash($Path) {
    $stream = [IO.File]::OpenRead($Path)
    $hasher = [Security.Cryptography.SHA256]::Create()
    try {
        return [BitConverter]::ToString($hasher.ComputeHash($stream)).Replace('-', '')
    } finally {
        $hasher.Dispose()
        $stream.Dispose()
    }
}

try {
    Import-Module (Join-Path $PSHOME 'Modules\Microsoft.PowerShell.Security\Microsoft.PowerShell.Security.psd1') -ErrorAction Stop
    $manifest = Get-Content -LiteralPath (Join-Path $PSScriptRoot 'assets.json') -Raw | ConvertFrom-Json
    $asset = $manifest.python
    if ([IO.Path]::GetFileName($asset.file) -ne $asset.file) { throw 'Invalid Python archive name.' }
    $archive = Join-Path (Join-Path $PSScriptRoot 'assets') $asset.file
    if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) {
        $cache = Join-Path $env:LOCALAPPDATA 'Kiterow\Fansub Automatons\downloads'
        [IO.Directory]::CreateDirectory($cache) | Out-Null
        $archive = Join-Path $cache ($asset.sha256.Substring(0, 12) + '-' + $asset.file)
        if ((Test-Path -LiteralPath $archive -PathType Leaf) -and (Get-ArchiveHash $archive) -ne $asset.sha256) { Remove-Item -LiteralPath $archive -Force }
        if (-not (Test-Path -LiteralPath $archive -PathType Leaf)) {
            $pending = $archive + '.' + [guid]::NewGuid().ToString('N') + '.part'
            try {
                Invoke-WebRequest -Uri $asset.url -OutFile $pending -UseBasicParsing -TimeoutSec 120
                if ((Get-ArchiveHash $pending) -ne $asset.sha256) { throw 'The Python download failed SHA-256 verification.' }
                Move-Item -LiteralPath $pending -Destination $archive -Force
            } finally {
                if (Test-Path -LiteralPath $pending) { Remove-Item -LiteralPath $pending -Force }
            }
        }
    }
    if ((Get-ArchiveHash $archive) -ne $asset.sha256) { throw 'The Python archive failed SHA-256 verification.' }

    $pythonRoot = $env:FANSUB_BOOTSTRAP
    if (-not $pythonRoot) {
        if ($asset.file -notmatch '^python-(\d+\.\d+\.\d+)\.zip$') { throw 'Invalid Python version.' }
        $pythonRoot = Join-Path $env:LOCALAPPDATA ('Kiterow\Fansub Automatons\python-' + $Matches[1])
    }
    $destination = [IO.Path]::GetFullPath($pythonRoot)
    [IO.Directory]::CreateDirectory($destination) | Out-Null
    $lock = [IO.File]::Open((Join-Path $destination 'bootstrap.lock'), [IO.FileMode]::OpenOrCreate, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    try {
        $python = Join-Path $destination 'tools\python.exe'
        $library = Join-Path $destination 'tools\python313.dll'
        $marker = Join-Path $destination 'verified.sha256'
        if (-not (Test-Path -LiteralPath $marker) -or (Get-Content -LiteralPath $marker -Raw).Trim() -ne $asset.sha256 -or -not (Test-Path -LiteralPath $python -PathType Leaf) -or -not (Test-Path -LiteralPath $library -PathType Leaf)) {
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            $zip = [IO.Compression.ZipFile]::OpenRead($archive)
            try {
                foreach ($entry in $zip.Entries) {
                    $target = [IO.Path]::GetFullPath((Join-Path $destination $entry.FullName))
                    if (-not $target.StartsWith($destination + '\', [StringComparison]::OrdinalIgnoreCase)) { throw 'Unsafe Python archive path.' }
                    if ($entry.Name) {
                        [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($target)) | Out-Null
                        [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target, $true)
                    }
                }
            } finally {
                $zip.Dispose()
            }
        }
        foreach ($binary in @($python, $library)) {
            $signature = Get-AuthenticodeSignature -LiteralPath $binary
            if ($signature.Status -ne 'Valid' -or $signature.SignerCertificate.Subject -notlike '*O=Python Software Foundation,*') {
                throw 'Python publisher signature could not be verified.'
            }
        }
        [IO.File]::WriteAllText($marker, $asset.sha256)
        if (-not (Test-Path -LiteralPath $python -PathType Leaf)) { throw 'The private Python installation is incomplete.' }
        if ($ResultFile) { [IO.File]::WriteAllText($ResultFile,$python) }
    } finally {
        $lock.Dispose()
    }
} catch {
    [Console]::Error.WriteLine($_.Exception.Message)
    exit 1
}
