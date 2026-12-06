<#
.SYNOPSIS
    Install or upgrade google-colab-cli (Windows-native fork) via uv tool.
.DESCRIPTION
    Downloads the latest (or specified) release wheel and SHA256SUMS.txt from
    https://github.com/syedazeez337/google-colab-cli/releases, verifies the
    SHA-256 checksum, and installs `colab` in an isolated uv tool environment.
.EXAMPLE
    powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/syedazeez337/google-colab-cli/main/install.ps1 | iex"
#>
param(
    [string]$Version = "latest",
    [string]$PythonVersion = "3.12",
    [switch]$NoModifyPath
)

$ErrorActionPreference = "Stop"
$Repo = "syedazeez337/google-colab-cli"
$Headers = @{
    "User-Agent" = "google-colab-cli-installer"
    "Accept"     = "application/vnd.github+json"
}

function Ensure-Uv {
    if (Get-Command "uv" -ErrorAction SilentlyContinue) {
        return
    }
    Write-Host "[colab] Installing prerequisite: Astral uv..." -ForegroundColor Cyan
    powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
    $uvBin = Join-Path $HOME ".local\bin"
    if (Test-Path $uvBin) {
        $env:Path = "$uvBin;$env:Path"
    }
    if (-not (Get-Command "uv" -ErrorAction SilentlyContinue)) {
        throw "uv was installed but not found on PATH. Restart your terminal and re-run."
    }
}

Ensure-Uv

$ReleaseApi = if ($Version -eq "latest") {
    "https://api.github.com/repos/$Repo/releases/latest"
} else {
    $tag = if ($Version.StartsWith("v")) { $Version } else { "v$Version" }
    "https://api.github.com/repos/$Repo/releases/tags/$tag"
}

Write-Host "[colab] Fetching release metadata from $Repo ($Version)..." -ForegroundColor Cyan
$Release = Invoke-RestMethod -Uri $ReleaseApi -Headers $Headers
$WheelAsset = $Release.assets | Where-Object { $_.name -like "*.whl" } | Select-Object -First 1
$SumsAsset = $Release.assets | Where-Object { $_.name -eq "SHA256SUMS.txt" } | Select-Object -First 1

if (-not $WheelAsset) {
    throw "No .whl asset found in release $($Release.tag_name)."
}

$TmpDir = Join-Path ([System.IO.Path]::GetTempPath()) ("colab-install-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null

try {
    $WheelPath = Join-Path $TmpDir $WheelAsset.name
    Write-Host "[colab] Downloading $($WheelAsset.name)..." -ForegroundColor Cyan
    Invoke-WebRequest -Uri $WheelAsset.browser_download_url -OutFile $WheelPath -Headers $Headers

    if ($SumsAsset) {
        $SumsPath = Join-Path $TmpDir "SHA256SUMS.txt"
        Invoke-WebRequest -Uri $SumsAsset.browser_download_url -OutFile $SumsPath -Headers $Headers
        $ExpectedLine = Get-Content $SumsPath | Where-Object { $_ -match [regex]::Escape($WheelAsset.name) } | Select-Object -First 1
        if (-not $ExpectedLine) {
            throw "SHA256SUMS.txt did not contain an entry for $($WheelAsset.name)."
        }
        $ExpectedHash = ($ExpectedLine.Trim() -split "\s+")[0].ToLowerInvariant()
        $ActualHash = (Get-FileHash -Path $WheelPath -Algorithm SHA256).Hash.ToLowerInvariant()
        if ($ActualHash -ne $ExpectedHash) {
            throw "SHA-256 checksum mismatch for $($WheelAsset.name)! Expected $ExpectedHash, got $ActualHash."
        }
        Write-Host "[colab] SHA-256 verified ($ActualHash)." -ForegroundColor Green
    }

    Write-Host "[colab] Installing via uv tool (Python $PythonVersion)..." -ForegroundColor Cyan
    uv tool install --force --python $PythonVersion $WheelPath
    if ($LASTEXITCODE -ne 0) {
        throw "uv tool install failed with exit code $LASTEXITCODE."
    }

    $BinDir = if ($env:UV_TOOL_BIN_DIR) { $env:UV_TOOL_BIN_DIR } else { Join-Path $HOME ".local\bin" }
    if (-not $NoModifyPath) {
        $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
        $Entries = @()
        if ($UserPath) { $Entries = $UserPath -split ";" | Where-Object { $_ } }
        if ($Entries -notcontains $BinDir) {
            $NewPath = if ($UserPath) { "$UserPath;$BinDir" } else { $BinDir }
            [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
            Write-Host "[colab] Added $BinDir to your User PATH." -ForegroundColor Green
        }
        if (($env:Path -split ";") -notcontains $BinDir) {
            $env:Path = "$BinDir;$env:Path"
        }
    }

    $ColabExe = Join-Path $BinDir "colab.exe"
    if (Test-Path $ColabExe) {
        $VerOut = & $ColabExe version
        Write-Host "[colab] Installed: $ColabExe ($VerOut)" -ForegroundColor Green
    } else {
        Write-Host "[colab] Installation complete! Open a new terminal and run: colab version" -ForegroundColor Green
    }
    Write-Host "[colab] Upgrade later:   colab update --install"
    Write-Host "[colab] Uninstall later: uv tool uninstall google-colab-cli"
} finally {
    if (Test-Path $TmpDir) {
        Remove-Item -Recurse -Force $TmpDir -ErrorAction SilentlyContinue
    }
}
