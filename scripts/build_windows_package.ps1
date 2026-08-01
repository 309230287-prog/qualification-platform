param(
    [string]$InnoSetupCompiler = "ISCC.exe",
    [string]$PopplerRoot = "",
    [string]$StagePath = "packaging\.delivery-stage"
)

$ErrorActionPreference = "Stop"
$ProjectRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $ProjectRoot

function Assert-ProjectChild([string]$Path, [string]$Label) {
    $resolvedProject = [System.IO.Path]::GetFullPath($ProjectRoot).TrimEnd('\')
    $resolvedTarget = [System.IO.Path]::GetFullPath((Join-Path $ProjectRoot $Path))
    if (-not $resolvedTarget.StartsWith($resolvedProject + '\', [System.StringComparison]::OrdinalIgnoreCase)) {
        throw "$Label must stay inside the project directory: $resolvedTarget"
    }
    return $resolvedTarget
}

function Assert-NativeCommandSucceeded([string]$Label) {
    if ($LASTEXITCODE -ne 0) {
        throw "$Label failed with exit code $LASTEXITCODE"
    }
}

$Version = (uv run python -c "from app.core.version import APP_VERSION; print(APP_VERSION)").Trim()
if (-not $Version) {
    throw "Application version could not be determined."
}
$PreviewVersion = "$Version-ocr-preview.1"
$ExpectedInstaller = Join-Path $ProjectRoot "release\资质整理平台-0.1.21-OCR验证版-Setup-$PreviewVersion.exe"
if (Test-Path -LiteralPath $ExpectedInstaller) {
    throw "Release already exists and will not be overwritten: $ExpectedInstaller"
}

if (-not $PopplerRoot) {
    $PopplerRoot = Join-Path $HOME ".cache\codex-runtimes\codex-primary-runtime\dependencies\native\poppler"
}
$PopplerRoot = [System.IO.Path]::GetFullPath($PopplerRoot)
$PopplerExecutable = Join-Path $PopplerRoot "Library\bin\pdftoppm.exe"
if (-not (Test-Path -LiteralPath $PopplerExecutable -PathType Leaf)) {
    throw "Poppler runtime is incomplete. Missing pdftoppm.exe: $PopplerExecutable"
}
$env:QUALIFICATION_POPPLER_ROOT = $PopplerRoot
Write-Host "Using Poppler: $PopplerExecutable"

uv run pytest
Assert-NativeCommandSucceeded "Test suite"
uv run ruff check app tests scripts
Assert-NativeCommandSucceeded "Ruff"
npm ci --ignore-scripts --no-audit --no-fund
Assert-NativeCommandSucceeded "Frontend dependency restore"

$ResolvedStage = Assert-ProjectChild $StagePath "Delivery stage"
uv run python scripts\prepare_delivery.py --project-root $ProjectRoot --stage-root $ResolvedStage
Assert-NativeCommandSucceeded "Delivery stage preparation"
$env:QUALIFICATION_DELIVERY_STAGE = $ResolvedStage

$BuildDirectory = Assert-ProjectChild "build" "Build directory"
$DistDirectory = Assert-ProjectChild "dist" "Distribution directory"
if (Test-Path -LiteralPath $BuildDirectory) {
    Remove-Item -LiteralPath $BuildDirectory -Recurse -Force
}
if (Test-Path -LiteralPath $DistDirectory) {
    Remove-Item -LiteralPath $DistDirectory -Recurse -Force
}

uv run python -m PyInstaller --clean --noconfirm packaging\qualification_platform.spec
Assert-NativeCommandSucceeded "PyInstaller"

$BundleDirectory = Join-Path $ProjectRoot "dist\QualificationPlatform"
$BundleVerification = Join-Path $ProjectRoot "release\资质整理平台-$PreviewVersion-bundle-verification.json"
uv run python scripts\verify_delivery.py --bundle-dir $BundleDirectory --report $BundleVerification
Assert-NativeCommandSucceeded "Delivery verification"

$CompilerCommand = Get-Command $InnoSetupCompiler -ErrorAction SilentlyContinue
if (-not $CompilerCommand) {
    $CompilerCandidates = @(
        (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
        "C:\Program Files (x86)\Inno Setup 6\ISCC.exe"
        "C:\Program Files\Inno Setup 6\ISCC.exe"
    )
    $DetectedCompiler = $CompilerCandidates |
        Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } |
        Select-Object -First 1
    if ($DetectedCompiler) {
        $CompilerCommand = Get-Command $DetectedCompiler -ErrorAction Stop
    }
}
if (-not $CompilerCommand) {
    throw "Inno Setup compiler not found: $InnoSetupCompiler"
}

& $CompilerCommand.Source installer\qualification_platform.iss
Assert-NativeCommandSucceeded "Inno Setup"
if (-not (Test-Path -LiteralPath $ExpectedInstaller -PathType Leaf)) {
    throw "Installer output was not created: $ExpectedInstaller"
}

$Hash = Get-FileHash -Algorithm SHA256 -LiteralPath $ExpectedInstaller
$Hash.Hash | Set-Content -Encoding ASCII -LiteralPath "$ExpectedInstaller.sha256"
$ReleaseManifest = Join-Path $ProjectRoot "release\资质整理平台-0.1.21-OCR验证版-Setup-$PreviewVersion.manifest.json"
uv run python scripts\create_release_manifest.py `
    --version $PreviewVersion `
    --installer $ExpectedInstaller `
    --bundle-dir $BundleDirectory `
    --output $ReleaseManifest
Assert-NativeCommandSucceeded "Release manifest"

Write-Host "Installer: $ExpectedInstaller"
Write-Host "SHA256: $($Hash.Hash)"
Write-Host "Manifest: $ReleaseManifest"
